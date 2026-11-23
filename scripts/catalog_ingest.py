#!/usr/bin/env python3
"""Bulk-ingest a provider's FULL endpoint surface into `src/treg/catalog/<provider>.extended.yaml`.

    uv run python scripts/catalog_ingest.py tikhub
    uv run python scripts/catalog_ingest.py dataforseo justoneapi
    uv run python scripts/catalog_ingest.py all --refresh

The hand-curated `<provider>.yaml` (tier: core) stays the quality tier: capability-mapped, live
verified, with captured example responses. This script produces the *coverage* tier — every route
the provider exposes, machine-generated, unmapped and unverified — so an agent browsing the
marketplace sees the real breadth of what a key unlocks.

Properties this script guarantees (they are why it exists instead of a one-off scrape):
  - **re-runnable**: same upstream in, byte-identical file out. Endpoints sort by (platform, path);
    nothing carries a timestamp except `source.ingested`, which only moves when the data does.
  - **core wins**: any (method, path) already in the provider's core yaml is skipped, never duplicated.
  - **cached**: downloads land in ~/.cache/treg-catalog-ingest (override TREG_INGEST_CACHE);
    `--refresh` re-fetches. Nothing is cached inside the repo.
  - **secret-safe**: generated files never contain credentials. Replicate's official collection
    requires `REPLICATE_API_TOKEN`; the token is used only as a request header.

See docs/context/architecture/catalog.md for the extended-entry schema.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "src" / "treg" / "catalog"
CACHE = Path(os.environ.get("TREG_INGEST_CACHE") or (Path.home() / ".cache" / "treg-catalog-ingest"))

def pricing_evidence_file(name: str) -> Path:
    """Read operator-supplied evidence without depending on a private checkout."""
    directory = os.environ.get("TREG_CATALOG_EVIDENCE_DIR")
    if not directory:
        raise ValueError("Set TREG_CATALOG_EVIDENCE_DIR to your pricing evidence directory")
    path = Path(directory).expanduser() / name
    if not path.is_file():
        raise FileNotFoundError(f"Missing pricing evidence: {path}")
    return path


CJK = re.compile("[　-鿿＀-￯]")


class _TolerantLoader(yaml.SafeLoader):
    """SafeLoader that survives real-world specs — DataForSEO's has a bare `=` enum value, which
    YAML 1.1 reserves as the 'default value' tag and SafeLoader refuses to construct."""


_TolerantLoader.add_constructor("tag:yaml.org,2002:value", lambda loader, node: node.value)
# ...and an example date the spec writes as an impossible timestamp (month 13) stays a string.
_TolerantLoader.add_constructor("tag:yaml.org,2002:timestamp", lambda loader, node: node.value)


def fetch(url: str, key: str, *, refresh: bool = False, headers: dict[str, str] | None = None) -> bytes:
    """GET `url` through curl, cached on disk by `key`. Tolerates a truncated body (see tikhub)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    blob = CACHE / key
    if blob.is_file() and not refresh:
        return blob.read_bytes()
    cmd = ["curl", "-sSL", "--max-time", "300", "-o", str(blob)]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True)
    if not blob.is_file() or blob.stat().st_size == 0:
        raise SystemExit(f"fetch failed: {url}\n{proc.stderr.decode()[:400]}")
    return blob.read_bytes()


def salvage_json_map(text: str, at_key: str) -> dict:
    """Parse the `at_key` object of a JSON document that may be TRUNCATED mid-stream.

    api.tikhub.io/openapi.json is cut off by the origin at ~840 KB (reproducible across encodings
    and clients), so a plain json.loads yields nothing at all. Decoding entry-by-entry keeps every
    complete member and drops only the one that was cut.
    """
    dec = json.JSONDecoder()
    start = text.index(f'"{at_key}"')
    pos = text.index("{", start) + 1
    out: dict = {}
    while True:
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(text) or text[pos] != '"':
            break
        try:
            key, pos = dec.raw_decode(text, pos)
            pos = text.index(":", pos) + 1
            while text[pos] in " \t\r\n":
                pos += 1
            val, pos = dec.raw_decode(text, pos)
        except (ValueError, IndexError):
            break
        out[key] = val
    return out


ZERO_WIDTH = re.compile("[​-‏‪-‮﻿]")


def clean(s: str) -> str:
    """Collapse whitespace and drop the zero-width joiners providers sprinkle through their docs."""
    return " ".join(ZERO_WIDTH.sub("", s or "").split()).strip()


def english(s: str) -> str:
    """TikHub summaries contain Chinese text followed by English text; keep the English half."""
    s = clean(s)
    parts = s.split("/")
    for i in range(len(parts)):
        cand = "/".join(parts[i:]).strip()
        if cand and not CJK.search(cand):
            return cand
    return s


def titlecase(slug: str) -> str:
    words = re.split(r"[_\-]+", slug)
    return " ".join(words).strip().capitalize()


def short_name(candidate: str, summary: str) -> str:
    """`candidate` as an endpoint's short display `name`, or "" when it adds nothing.

    A name is only worth carrying when the upstream spec offers a real human title that is
    DISTINCT from the description we keep verbatim in `summary`: non-empty after cleaning, no
    CJK left, fits a row heading (≤60 chars — the validator's cap), and not just the summary
    (or its first 60 chars) restated.
    """
    cand = english(candidate or "")
    if not cand or CJK.search(cand) or len(cand) > 60:
        return ""
    if cand.lower() in (clean(summary or "").lower(), clean(summary or "")[:60].lower()):
        return ""
    return cand


def slug_id(provider: str, path: str) -> str:
    return f"{provider}.{re.sub(r'[^a-z0-9]+', '-', path.lower().lstrip('/')).strip('-')}"


def core_routes(provider: str) -> set[tuple[str, str]]:
    """(METHOD, path) pairs already curated in the provider's core yaml — those win."""
    f = CATALOG / f"{provider}.yaml"
    if not f.is_file():
        return set()
    data = yaml.safe_load(f.read_text()) or {}
    return {
        (str(ep.get("method", "")).upper(), str(ep.get("path", "")))
        for ep in (data.get("endpoints") or [])
    }


def carry_verification(provider: str, endpoints: list[dict], *, carry_capability: bool = True,
                       carry_input: bool = True, fresh_price_note: bool = False) -> int:
    """Re-attach reviewed fields from the extended file being replaced.

    Those fields are the only ones NOT derived from upstream: verification stamps are the result
    of an actual paid call made by scripts/catalog_verify_extended.py.

    `carry_input=False` for a provider that publishes a machine-readable request schema. Carrying
    `input` freezes a generated row's parameters at the revision that first created it, and no
    later re-ingest can refresh them: 36 AnyAPI rows lost `cursor` that way and could not be
    paginated from the catalog, while sibling rows generated later carried it. `name` (the short display
    title) and `kind` (data | action | account | utility - a reviewed judgement the ingest cannot
    re-derive) are carried on the same guard. A provider may also carry reviewed `capability`
    mappings; AIGC coverage ingesters disable that option because comparison membership belongs
    only in core.
    Regenerating the file must not silently discard them, so they are carried across by id, as long as the
    route itself (method + path) still matches — a route that moved is a different endpoint and
    its old result means nothing.

    When enabled, a carried `capability` decides the row's platform (its first segment): review
    sometimes refines the ingest guess (e.g. douyin -> douyin-xingtu, tiktok -> tiktok-shop).

    A stamp carries its `test_request` with it. The generated request is our best guess from the
    docs; a request stamped `verified` is one we watched succeed, including the case where the
    verifier had to repair it (a page-size knob the endpoint rejected). Regenerating the guess over
    the top of a proven request would drop the stamp on the next ingest and re-bill the call to
    learn what the file already knew. `--refresh` re-fetches the docs; re-verifying is what
    replaces a proven request, not re-ingesting.

    A provider keeps its reviewed `price` whole, note included. With `fresh_price_note` the fresh
    note is written over the carried one (AnyAPI's names its sources and failover ceiling).
    """
    old_file = CATALOG / f"{provider}.extended.yaml"
    old = ({ep["id"]: ep for ep in (yaml.safe_load(old_file.read_text()) or {}).get("endpoints") or []}
           if old_file.is_file() else {})
    added = catalog_added_dates()
    today = datetime.now(UTC).date().isoformat()
    kept = 0
    for ep in endpoints:
        # `added` is carried by id from ANY catalog file, and before the route check below: a tool
        # whose route moved, or that was promoted to core and back, is still the tool that reached
        # main that day. Only an id the catalog has never had gets today's UTC date.
        ep["added"] = added.get(ep["id"], today)
        prev = old.get(ep["id"])
        if not prev or prev.get("method") != ep.get("method") or prev.get("path") != ep.get("path"):
            place_added(ep)
            continue
        fresh_note = (ep.get("price") or {}).get("note") if fresh_price_note else None
        carried_fields = [
            "verified", "example_response", "unverified", "name", "kind", "platform_blocked", "platform_account",
            # Reviewed per-row facts no spec carries: the outcome and settle rules, why a row
            # cannot be tested, and a retired/broken `status`. Dropping them on a re-ingest
            # silently un-checks and un-retires rows.
            "expect", "error", "miss", "not_found", "reserve", "settle", "bill", "untestable",
            "status", "status_note", "superseded_by",
            # A caller-facing caveat about the whole tool, written by a reviewer: no ingest writes one.
            "note",
            # Whether the row handles a person's data: a reviewed decision, true or false.
            "people_data",
            # A reviewed cache decision: no ingest writes one on a row.
            "cache",
            # Meta publishes no machine-readable request schema or grant matrix. These contracts
            # are reviewed against its HTML docs and must survive the next deterministic ingest.
            "authorization_methods", "authorization_paths",
            "required_scopes", "required_resource", "token_type",
        ]
        if prev.get("price") is not None:
            # A price and its provenance are one reviewed fact: an absent provenance inherits the
            # provider's default and a null one opts the row out, whatever the fresh entry says.
            ep["price"] = prev["price"]
            if "provenance" in prev:
                ep["provenance"] = prev["provenance"]
            else:
                ep.pop("provenance", None)
        for key in ("price", "expect", "reserve", "settle", "bill", "error", "miss", "not_found"):
            if key in prev and prev[key] is None:
                ep[key] = None  # a reviewed opt-out of the provider's default
        if carry_input:
            carried_fields.append("input")
        if carry_capability:
            carried_fields.append("capability")
        for field in carried_fields:
            if field == "platform_blocked" and (ep.get("resource_ownership") or {}).get("requires"):
                # The block stood in for ownership the row could not express; declared ownership
                # supersedes it, and carrying it would keep a now-owned reader off the shared key.
                continue
            if prev.get(field) is not None:
                ep[field] = prev[field]
        if fresh_note and isinstance(ep.get("price"), dict):
            ep["price"] = {**ep["price"], "note": fresh_note}
        if carry_capability and prev.get("capability") is not None:
            # the reviewed capability's platform wins over the ingest guess
            ep["platform"] = prev["capability"].split(".")[0]
        if prev.get("verified"):
            kept += 1
            if prev.get("test_request") is not None:
                ep["test_request"] = prev["test_request"]
                ep.pop("untestable", None)
        place_added(ep)
    return kept


def catalog_added_dates() -> dict[str, str]:
    """id -> `added` over every catalog file, core and extended."""
    out = {}
    for path in CATALOG.glob("*.yaml"):
        doc = yaml.safe_load(path.read_text())
        for ep in (doc.get("endpoints") or []) if isinstance(doc, dict) else []:
            if isinstance(ep, dict) and ep.get("id") and ep.get("added"):
                out[str(ep["id"])] = str(ep["added"])
    return out


def place_added(ep: dict) -> None:
    """Move `added` next to `verified` (after `id` when unverified), where catalog_added.py puts it,
    so a re-ingest does not reorder rows the backfill or the helper wrote."""
    day = ep.pop("added")
    anchor = "verified" if "verified" in ep else "id"
    items = list(ep.items())
    ep.clear()
    for key, value in items:
        ep[key] = value
        if key == anchor:
            ep["added"] = day


def write_extended(provider: str, source: dict, endpoints: list[dict], notes: list[str],
                   *, carry_capability: bool = True, carry_input: bool = True,
                   fresh_price_note: bool = False, after_carry=None) -> Path:
    carried = carry_verification(provider, endpoints, carry_capability=carry_capability,
                                 carry_input=carry_input, fresh_price_note=fresh_price_note)
    if carried:
        print(f"  carried {carried} verification stamp(s) forward", file=sys.stderr)
    for ep in endpoints if after_carry else ():
        after_carry(ep)
    endpoints = sorted(endpoints, key=lambda e: (e["platform"], e["path"], e["method"]))
    seen: set[str] = set()
    for ep in endpoints:
        if ep["id"] in seen:
            raise SystemExit(f"{provider}: duplicate generated id {ep['id']}")
        seen.add(ep["id"])
    gaps = Counter(gap for ep in endpoints if (gap := ep.pop("scope_gap", None)))
    for gap, count in gaps.most_common():
        print(f"  scope gap on {count} route(s): {gap}", file=sys.stderr)
    for ep in endpoints:
        if ep.get("capability"):
            del ep["platform"]
    out = CATALOG / f"{provider}.extended.yaml"
    carry_note = (
        "# `capability` mappings (with their platform correction) are added later and carried across"
        if carry_capability else
        "# names and kinds are added later and carried across; capability mappings stay in core"
    )
    header = [
        f"# {provider} - EXTENDED tier: the provider's full endpoint surface, machine-generated by",
        "# scripts/catalog_ingest.py. Do not hand-edit; re-run the script instead. Entries start with",
        "# no capability, no verification and no example response - verification stamps and reviewed",
        carry_note,
        f"# re-ingests by id via carry_verification. Routes curated in core {provider}.yaml are excluded here.",
    ]
    header += [f"# {n}" if n else "#" for n in notes]
    body = yaml.safe_dump(
        {"provider": provider, "source": source, "endpoints": endpoints},
        sort_keys=False,
        allow_unicode=True,
        width=4096,
        default_flow_style=False,
    )
    out.write_text("\n".join(header) + "\n\n" + body)
    one_vocabulary(out)
    return out


def one_vocabulary(path: Path) -> None:
    """Rewrite a generated file's parameter declarations into the one type vocabulary, by the
    rules `scripts/catalog_param_types.py` applies to the catalog."""
    try:
        from catalog_param_types import File, Report  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        from scripts.catalog_param_types import File, Report
    samples: dict = {}
    File(path, Report(), samples).collect()
    path.write_text(File(path, Report(), samples).rewrite(), encoding="utf-8")


# path segment after /api/v1/ → platform slug. Absent = use the segment as-is.
TIKHUB_PLATFORM = {"twitter": "x", "hybrid": "web"}
TIKHUB_PLATFORM.update({k: k.replace("_", "-") for k in ("wechat_channels", "wechat_mp", "wechat_search")})
# utility families, not data: solved captchas, throwaway inboxes, the account's own meter, the
# iOS-shortcut installer, the MCP bridge and the Sora2 video generator.
TIKHUB_SKIP = {"captcha", "temp_mail", "ios_shortcut", "mcp", "sora2", "tikhub", "health", "downloader"}


# api.tikhub.io/openapi.json is served truncated (see the note in ingest_tikhub),
# which costs us the parameter block of most routes. TikHub's published docs are an Apifox
# site, and Apifox serves the same project as JSON through the API its own front-end calls — no
# auth, no truncation, and richer than the OpenAPI: every parameter carries a `sampleValue`, the
# working example value TikHub themselves demo the endpoint with. That is what makes a generated
# `test_request` a real call rather than a guess.
#
#   /api/v1/published-projects/domains/<domain>   → the project + branch ids
#   /api/v1/published-projects/<id>/http-api-tree → every documented operation, with its api id
#   /api/v1/published-projects/<id>/http-apis/<n> → one operation: parameters, requestBody, samples

TIKHUB_DOCS = "https://docs.tikhub.io"
_JSON_HDR = {"accept": "application/json"}

# Parameters that name the CALLER's own infrastructure or credentials. A test request must never
# invent a value for these — an endpoint that truly needs one cannot be verified with a bare key.
TIKHUB_PARAM_SKIP = {
    "cookie", "cookies", "proxy", "proxy_url", "token", "api_key", "apikey", "authorization",
    "x-api-key", "session", "sessionid", "auth", "access_token", "refresh_token",
}
# Page-size knobs. Clamped to the smallest useful page: it keeps the captured example small and,
# on the per-result endpoints, keeps the call cheap.
TIKHUB_COUNT_PARAMS = {
    "count", "limit", "size", "num", "number", "page_size", "pagesize", "per_page", "perpage",
    "page_count", "pagecount", "page_size_", "result_count",
}
TIKHUB_TEST_COUNT = 5


def tikhub_docs_apis(refresh: bool) -> dict[str, dict]:
    """`path` → the Apifox operation object (parameters, requestBody, sampleValues)."""
    proj = json.loads(fetch(
        f"{TIKHUB_DOCS}/api/v1/published-projects/domains/docs.tikhub.io",
        "tikhub_apifox_project.json", refresh=refresh, headers=_JSON_HDR,
    ))["data"]
    pid = proj["id"]
    tree = json.loads(fetch(
        f"{TIKHUB_DOCS}/api/v1/published-projects/{pid}/http-api-tree?locale=en-US",
        "tikhub_apifox_tree.json", refresh=refresh, headers=_JSON_HDR,
    ))["data"]

    ids: list[int] = []

    def walk(nodes: list) -> None:
        for n in nodes:
            api = n.get("api") or {}
            if api.get("id") and api.get("path"):
                ids.append(api["id"])
            walk(n.get("children") or [])

    walk(tree)
    todo = [i for i in ids if refresh or not (CACHE / "tikhub_apifox" / f"{i}.json").is_file()]
    if todo:
        print(f"  fetching {len(todo)} documented operation(s) from the Apifox docs API…", file=sys.stderr)

        def one(api_id: int) -> None:
            fetch(f"{TIKHUB_DOCS}/api/v1/published-projects/{pid}/http-apis/{api_id}?locale=en-US",
                  f"tikhub_apifox/{api_id}.json", refresh=refresh, headers=_JSON_HDR)

        (CACHE / "tikhub_apifox").mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(one, todo))

    out: dict[str, dict] = {}
    for api_id in ids:
        blob = CACHE / "tikhub_apifox" / f"{api_id}.json"
        if not blob.is_file():
            continue
        try:
            data = json.loads(blob.read_text())["data"]
        except (ValueError, KeyError):
            continue
        if data.get("path"):
            out[data["path"]] = data
    return out


def tikhub_docs_schemas(refresh: bool) -> dict[str, dict]:
    """`#/definitions/<id>` targets — the shared request/response models a requestBody may $ref."""
    proj = json.loads(fetch(
        f"{TIKHUB_DOCS}/api/v1/published-projects/domains/docs.tikhub.io",
        "tikhub_apifox_project.json", refresh=refresh, headers=_JSON_HDR,
    ))["data"]
    raw = json.loads(fetch(
        f"{TIKHUB_DOCS}/api/v1/published-projects/{proj['id']}/data-schemas",
        "tikhub_apifox_schemas.json", refresh=refresh, headers=_JSON_HDR,
    ))["data"]
    return {str(s["id"]): (s.get("jsonSchema") or {}) for s in raw if s.get("id")}


def _schema_example(schema: dict, defs: dict, depth: int = 0):
    """A concrete value for `schema`, built only from values the docs actually state.

    Returns None when the docs state none — a request body we invented would test our imagination,
    not the endpoint. Arrays are built with a SINGLE item: these are batch routes, and on a
    per-result price a 10-id example body costs 10x for no extra information.
    """
    if depth > 4 or not isinstance(schema, dict):
        return None
    ref = schema.get("$ref")
    if ref:
        return _schema_example(defs.get(str(ref).rsplit("/", 1)[-1]) or {}, defs, depth + 1)
    for key in ("default", "example"):
        if schema.get(key) not in (None, "", [], {}):
            return schema[key]
    examples = schema.get("examples") or []
    if examples and examples[0] not in (None, ""):
        return examples[0]
    stype = schema.get("type")
    if stype == "array":
        item = _schema_example(schema.get("items") or {}, defs, depth + 1)
        return None if item is None else [item]
    if stype == "object":
        props = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        out = {}
        for name, sub in props.items():
            val = _schema_example(sub if isinstance(sub, dict) else {}, defs, depth + 1)
            if val is not None:
                out[name] = val
            elif name in required:
                return None  # a required field we cannot fill makes the whole body a guess
        return out
    return None


def _body_example(body_spec: dict, defs: dict):
    """The request body a test call should send, or None if the docs give us nothing usable."""
    for ex in body_spec.get("examples") or []:
        value = ex.get("value")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                continue
        if value in (None, ""):
            continue
        return value[:1] if isinstance(value, list) else value
    built = _schema_example(body_spec.get("jsonSchema") or {}, defs)
    if built is None and not body_spec.get("required"):
        return {}
    return built


def _param_value(p: dict):
    """The value a test request should send for parameter `p`, or None if the docs give us none.

    Order: TikHub's own demo value → the schema default → the first enum member. Anything else
    would be us inventing an id, and an invented id verifies nothing.
    """
    schema = p.get("schema") or {}
    for cand in (p.get("sampleValue"), schema.get("default")):
        if cand not in (None, "", [], {}):
            return cand
    enum = schema.get("enum") or []
    if enum:
        return enum[0]
    return None


def _coerce(value, ptype: str):
    if ptype == "integer" and isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    if ptype == "boolean" and isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value


def tikhub_input_and_test(op: dict, defs: dict, *, method: str = "GET",
                          spec_op: dict | None = None) -> tuple[dict, dict, str]:
    """Build an endpoint's `input` schema and `test_request` from one Apifox operation.

    Returns (input, test_request, reason). `test_request` is empty when the operation cannot be
    called blind — every such case gets a `reason` that ends up in the file as an `unverified:`
    note, so a human can see WHY rather than just that it is missing.

    Which parameters the test sends:
      - every REQUIRED one (if any of them has no documented value, there is no test request —
        guessing a user id produces a 404 that says nothing about the endpoint);
      - every optional one that carries a `sampleValue`, because TikHub marks the real selector
        optional all the time (fetch_user_profile's `uniqueId` is "optional" but the call is
        meaningless without it) — a plain schema default is left off instead, since the server
        applies it anyway;
      - page-size knobs clamped to TIKHUB_TEST_COUNT.
    """
    params = (op.get("parameters") or {}).get("query") or []
    body_spec = op.get("requestBody") or {}
    inp: dict = {}
    qs: dict = {}
    test_q: dict = {}
    unresolved: list[str] = []
    skipped: list[str] = []

    for p in params:
        name = p.get("name")
        if not name or p.get("enable") is False:
            continue
        schema = p.get("schema") or {}
        ptype = p.get("type") or schema.get("type") or "string"
        entry: dict = {"type": ptype, "required": bool(p.get("required"))}
        note = english(p.get("description") or "")
        if note:
            entry["note"] = note
        value = _param_value(p)
        if value not in (None, "", [], {}):
            entry["example"] = _coerce(value, ptype)
        if schema.get("enum"):
            entry["enum"] = schema["enum"]
        qs[name] = entry

        if name.lower() in TIKHUB_PARAM_SKIP:
            if p.get("required"):
                skipped.append(name)
            continue
        if name.lower() in TIKHUB_COUNT_PARAMS and ptype in ("integer", "number"):
            test_q[name] = TIKHUB_TEST_COUNT
            continue
        if value in (None, "", [], {}):
            if p.get("required"):
                unresolved.append(name)
            continue
        if p.get("required") or p.get("sampleValue") not in (None, "", [], {}):
            test_q[name] = _coerce(value, ptype)

    if qs:
        inp["queryParams"] = qs

    body = None
    if (body_spec.get("type") or "none") == "application/json":
        js = body_spec.get("jsonSchema") or {}
        if js.get("$ref"):
            js = defs.get(str(js["$ref"]).rsplit("/", 1)[-1]) or js
        inp["bodyType"] = "json"
        inp["body"] = {"type": js.get("type", "object"), "required": bool(body_spec.get("required"))}
        note = english(js.get("description") or "")
        if note:
            inp["body"]["note"] = note
        props = js.get("properties") or {}
        if props:
            inp["body"]["properties"] = {
                k: {"type": v.get("type", "string"),
                    **({"note": english(v["description"])} if isinstance(v, dict) and v.get("description") else {}),
                    **({"required": True} if k in set(js.get("required") or []) else {})}
                for k, v in props.items() if isinstance(v, dict)
            }
        body = _body_example(body_spec, defs)
        if body is None:
            unresolved.append("<request body>")
        # the same rule as for query params: a body field naming the caller's own cookie/token
        # cannot be filled by us, and the docs' placeholder ("your_vip_bilibili_cookie") would send
        # a call that fails for a reason the failure text would not explain
        elif isinstance(body, dict):
            own = sorted(k for k in body if k.lower() in TIKHUB_PARAM_SKIP)
            if own:
                skipped.extend(own)

    if skipped:
        return inp, {}, f"needs the caller's own {', '.join(skipped)}"
    if unresolved:
        return inp, {}, f"no documented value for required {', '.join(unresolved)}"

    test: dict = {}
    if test_q:
        test["queryParams"] = test_q
    if body is not None:
        test["body"] = body

    # The verb and the parameter POSITION are one decision, and they were being made from two
    # different documents. Apifox lists every TikTok-Ads parameter under `parameters.query` while
    # the OpenAPI declares the same route POST-with-a-JSON-body, so the generator emitted a POST
    # whose arguments sat in the query string — still uncallable, just for a new reason, and a
    # plain re-ingest would silently undo the hand correction. When the spec says
    # this method carries a JSON body and Apifox gave us no body of its own, the documented
    # "query" parameters ARE that body's fields.
    # `not _spec_declares_query`: relocate only where the spec puts EVERYTHING in the body. A route
    # that genuinely takes both — TikHub's zhihu scholar search is the one live example — keeps its
    # query string, and moving those params into the body would break a currently-correct endpoint.
    if (method not in ("GET", "HEAD", "DELETE") and body is None
            and _spec_wants_json_body(spec_op, method)
            and not _spec_declares_query(spec_op, method) and qs):
        inp.pop("queryParams", None)
        inp["bodyType"] = "json"
        inp["body"] = qs
        if "queryParams" in test:
            test["body"] = test.pop("queryParams")

    if not test:
        # no parameters at all: the route is callable bare, and an empty test_request is the
        # honest description of that call
        test = {"body": {}} if inp.get("bodyType") == "json" or (
            method not in ("GET", "HEAD", "DELETE") and _spec_wants_json_body(spec_op, method)
        ) else {"queryParams": {}}
    return inp, test, ""


def resolve_method(*, spec_op: dict | None, probed: str | None, documented: str = "") -> str:
    """Which HTTP verb this route takes, from the three sources that claim to know.

    Order matters and it was wrong. The provider's OWN OpenAPI wins whenever it names exactly one
    method for the route; only then do we fall back to the OPTIONS probe, then the docs portal, then
    the spec's first method, then GET. The probe infers a verb from a preflight, and a route that
    answers with a method LIST walks the probe's preference order and comes out `GET` no matter what
    the handler takes — so ranking it above the contract lets a guess overrule a published fact.

    (This is a hardening, not the cause of the 2026-08-17 TikTok-Ads breakage — see the note at the
    call site. Those routes really were GET when ingested; TikHub moved them afterwards.)
    """
    op = spec_op or {}
    spec_methods = [m.upper() for m in ("get", "post", "put", "patch", "delete") if m in op]
    if len(spec_methods) == 1:
        return spec_methods[0]
    return (probed or documented.upper() or (spec_methods[0] if spec_methods else "GET"))


def _spec_wants_json_body(spec_op: dict | None, method: str) -> bool:
    """Does the provider's OWN OpenAPI say this method carries a JSON request body?"""
    op = (spec_op or {}).get(method.lower()) or {}
    content = ((op.get("requestBody") or {}).get("content") or {})
    return any(str(k).startswith("application/json") for k in content)


def _spec_declares_query(spec_op: dict | None, method: str) -> bool:
    """…and does it ALSO declare query parameters for that method?"""
    op = (spec_op or {}).get(method.lower()) or {}
    return any(p.get("in") == "query" for p in (op.get("parameters") or []) if isinstance(p, dict))


def ingest_tikhub(refresh: bool) -> tuple[Path, dict]:
    card = json.loads(fetch(
        "https://api.tikhub.io/api/v1/tikhub/user/get_all_endpoints_info",
        "tikhub_rate_card.json", refresh=refresh,
    ))["data"]
    spec_text = fetch("https://api.tikhub.io/openapi.json", "tikhub_openapi.json", refresh=refresh)
    spec_paths = salvage_json_map(spec_text.decode("utf-8", "replace"), "paths")

    routes: dict[str, dict] = {}
    for row in card:
        # the rate card carries a few malformed uris — a stray \r\n, one missing its leading slash
        uri = row["endpoint_uri"].strip()
        if not uri.startswith("/"):
            uri = "/" + uri
        seg = uri.strip("/").split("/")
        if len(seg) < 4 or seg[0] != "api" or seg[1] != "v1" or seg[2] in TIKHUB_SKIP:
            continue
        routes.setdefault(uri, row)

    methods = tikhub_methods(sorted(routes), refresh=refresh)
    docs_apis = tikhub_docs_apis(refresh)
    docs_defs = tikhub_docs_schemas(refresh)
    skip = core_routes("tikhub")
    endpoints, from_spec, with_test, documented, dropped_undocumented = [], 0, 0, 0, 0
    for uri, row in routes.items():
        family = uri.strip("/").split("/")[2]
        platform = TIKHUB_PLATFORM.get(family, family.replace("_", "-"))
        op = spec_paths.get(uri) or {}
        doc_op = docs_apis.get(uri)
        # The SPEC decides whenever it declares exactly one method for the route — it is the
        # provider's own published contract, and it was wrong to rank it below an OPTIONS probe
        # that infers a verb from a preflight (a route answering with a list walks the preference
        # order below and comes out `GET`, whatever the handler actually takes).
        method = resolve_method(spec_op=op, probed=methods.get(uri),
                                documented=(doc_op or {}).get("method", ""))
        if (method, uri) in skip:
            continue
        label = titlecase(family)
        spec_summary = english((op.get(method.lower()) or {}).get("summary") or "")
        if CJK.search(spec_summary):
            spec_summary = ""  # a handful of routes are documented in Chinese only
        if spec_summary:
            from_spec += 1
            # TikHub's terse ones ("Home Feed", "Search user") lose their subject once the
            # endpoint is listed next to 22 other platforms — give it back
            summary = spec_summary if len(spec_summary) >= 16 else f"{label}: {spec_summary}"
        else:
            tail = uri.strip("/").split("/")[3:]
            where = "/".join(tail[:-1])
            summary = f"{label}: {titlecase(tail[-1]).lower()}" + (f" ({where})" if where else "")
        cost = Decimal(str(row.get("endpoint_cost") or 0))
        entry = {
            "id": slug_id("tikhub", uri.replace("/api/v1/", "")),
            "platform": platform,
            "method": method,
            "path": uri,
            "summary": summary,
        }
        # Apifox gives every documented operation a bilingual human title distinct
        # from the openapi summary — the English half is the display `name`.
        title = short_name((doc_op or {}).get("name") or "", summary)
        if title:
            entry["name"] = title
        # The provenance and the billing rule are the `defaults:` of tikhub.yaml.
        if cost == 0:
            entry["price"], entry["provenance"] = {"value": "0", "currency": "USD", "unit": "call"}, None
        else:
            entry["price"] = {"value": format(cost.normalize(), "f"), "currency": "USD", "per": 1, "unit": "call"}
        if doc_op is not None:
            documented += 1
            inp, test, reason = tikhub_input_and_test(doc_op, docs_defs, method=method, spec_op=op)
            if inp:
                entry["input"] = inp
            if test:
                entry["test_request"] = test
                with_test += 1
            elif reason:
                entry["untestable"] = reason
        else:
            # A route the rate card lists but the docs never describe is not usable inventory:
            # no parameter spec exists anywhere TikHub publishes, and spot checks 404 ("ghost
            # routes" the server enumerates but no longer serves). Dropped rather than catalogued;
            # they return automatically if TikHub ever documents them.
            dropped_undocumented += 1
            continue
        endpoints.append(entry)

    source = {
        "method": "openapi + provider rate card",
        "ingested": str(date.today()),
        "spec_urls": [
            "https://api.tikhub.io/openapi.json",
            "https://api.tikhub.io/api/v1/tikhub/user/get_all_endpoints_info",
            "https://docs.tikhub.io/api/v1/published-projects/{id}/http-api-tree",
        ],
    }
    notes = [
        "",
        "Route list + per-endpoint USD price come from TikHub's own free rate card endpoint",
        "(get_all_endpoints_info), which is authoritative and complete. openapi.json is served",
        f"TRUNCATED by the origin (~840 KB cap), so it supplied summaries for only {from_spec} routes;",
        "the rest have a summary derived from the route itself. A single-method OpenAPI declaration",
        "is method ground truth; OPTIONS is the fallback when the spec is absent or ambiguous.",
        "Skipped families: captcha, temp_mail, ios_shortcut, sora2, tikhub (own account), health.",
        "",
        f"`input` and `test_request` come from TikHub's Apifox docs API, which documents {documented}",
        "of these routes in full — parameter types, which are required, and a `sampleValue` per",
        f"parameter that is TikHub's own working demo value. {with_test} routes got a test request;",
        "the rest carry `untestable:` saying what is missing (a parameter only the caller can",
        f"supply, such as their own platform cookie). {dropped_undocumented} rate-card routes with no",
        "documentation anywhere were DROPPED entirely (ghost routes; several 404 live). `verified` +",
        "`example_response` are stamped later by scripts/catalog_verify_extended.py and are carried",
        "across re-ingests by id, so regenerating this file does not throw away live test results.",
    ]
    return write_extended("tikhub", source, endpoints, notes), {"from_spec": from_spec}


def tikhub_methods(paths: list[str], *, refresh: bool) -> dict[str, str]:
    """Ground-truth HTTP method per route, via an OPTIONS probe (405 + `allow:` header).

    Starlette answers a non-matching method with 405 before the handler runs, so the probe is free
    — critical here, because a bare GET against a route whose params are all optional would execute
    and bill (catalog.md, "Process - adding / curating a provider", step 6).

    A probe that comes back without an `allow:` header (transient 5xx, connection reset — TikHub
    does both under load) is a MISS, not an answer: it is retried in-process and never written to
    the cache. Caching misses is how the first run of this script left 1361 of 1404 routes falling
    back to the "GET" default, 128 of them wrongly (they are POST-only).
    """
    CACHE.mkdir(parents=True, exist_ok=True)
    blob = CACHE / "tikhub_methods.json"
    known: dict[str, str] = {}
    if blob.is_file() and not refresh:
        known = {k: v for k, v in json.loads(blob.read_text()).items() if v}
    todo = [p for p in paths if p not in known]
    if todo:
        print(f"  probing {len(todo)} route method(s) via OPTIONS…", file=sys.stderr)

        def probe(path: str) -> tuple[str, str]:
            for attempt in range(3):
                out = subprocess.run(
                    ["curl", "-sS", "-X", "OPTIONS", "-D", "-", "-o", "/dev/null",
                     "--max-time", "30", f"https://api.tikhub.io{path}"],
                    capture_output=True,
                ).stdout.decode("utf-8", "replace")
                m = re.search(r"^allow:\s*(.+)$", out, re.I | re.M)
                allowed = [a.strip().upper() for a in (m.group(1) if m else "").split(",") if a.strip()]
                for pref in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                    if pref in allowed:
                        return path, pref
                time.sleep(1 + attempt)
            return path, ""

        with ThreadPoolExecutor(max_workers=8) as pool:
            for path, method in pool.map(probe, todo):
                if method:
                    known[path] = method
        blob.write_text(json.dumps(known, indent=0, sort_keys=True))
    return {k: v for k, v in known.items() if v}


# /v3/<family>/<sub>/… → the platform the data is ABOUT (not the API family it lives under).
DFS_PLATFORM = {
    ("serp", "google"): "google", ("serp", "bing"): "bing", ("serp", "yahoo"): "yahoo",
    ("serp", "baidu"): "baidu", ("serp", "naver"): "naver", ("serp", "seznam"): "seznam",
    ("serp", "youtube"): "youtube", ("serp", "ai_summary"): "google", ("serp", "screenshot"): "google",
    ("keywords_data", "google_ads"): "google", ("keywords_data", "google_trends"): "google",
    ("keywords_data", "bing"): "bing",
    ("dataforseo_labs", "google"): "google", ("dataforseo_labs", "bing"): "bing",
    ("dataforseo_labs", "amazon"): "amazon", ("dataforseo_labs", "apple"): "app-store",
    ("business_data", "google"): "google", ("business_data", "tripadvisor"): "tripadvisor",
    ("business_data", "trustpilot"): "trustpilot",
    ("merchant", "amazon"): "amazon", ("merchant", "google"): "google",
    ("app_data", "google"): "google-play", ("app_data", "apple"): "app-store",
    ("ai_optimization", "chat_gpt"): "chatgpt", ("ai_optimization", "gemini"): "gemini",
    ("ai_optimization", "claude"): "claude", ("ai_optimization", "perplexity"): "perplexity",
    ("ai_optimization", "llm_mentions"): "ai-search",
    ("ai_optimization", "ai_keyword_data"): "ai-search",
}
# result readers and task bookkeeping — not a data call an agent would choose
DFS_PLUMBING = {
    "tasks_ready", "tasks_fixed", "id_list", "errors", "webhook_resend", "status",
    "available_filters", "locations", "languages", "locations_and_languages", "categories",
    "models", "versions", "user_data", "force_stop", "task_get",
}
DFS_DOCS = re.compile(r"https://docs\.dataforseo\.com/[^'\s\"]+")
# A /task_post-only family's result reader, in order of preference: one per family, never html
# (a raw page, not data) and never the account-wide tasks_ready (it lists every team's tasks on
# treg's shared account).
DFS_TASK_GET = ("task_get/advanced/{id}", "task_get/{id}", "task_get/regular/{id}")
# DataForSEO's per-task status codes (docs.dataforseo.com/v3/appendix/errors) as a task_get reads
# them. 20100/40601/40602 mean created, handed to the engine, in the queue. DataForSEO bills a task
# when it is POSTED, so an error the finished task reports is still a billed answer: the descriptor
# settles it at the charge the submission reported, never at zero (the provider decides).
DFS_TASK_PROGRESS = [20100, 40601, 40602]
# A task_post answers 20100, task created, where every other route answers the provider's 20000.
DFS_TASK_POSTED = {"path": "response.tasks.0.status_code", "op": "equals", "value": 20100}
DFS_TASK_FAILED = [40101, 40102, 40103, 40106, 40400, 40401, 40402, 40403, 40404, 40405, 40408,
                   50000, 50001, 50301, 50302, 50303, 50304, 50401, 50402]
# The on-page crawl's readers take the crawl's task id: in the path (summary) or in a one-element
# task array. The submitting team owns the id; a reader on treg's key checks it.
DFS_ON_PAGE_TASK = "on_page_task"
DFS_ON_PAGE_READERS = frozenset(f"/on_page/{name}" for name in (
    "content_parsing", "duplicate_content", "duplicate_tags", "keyword_density", "links",
    "microdata", "non_indexable", "pages", "pages_by_resource", "raw_html", "redirect_chains",
    "resources", "summary/{id}", "uncrawlable_resources", "waterfall"))


def dfs_task_get_row(post: dict, get_path: str, op: dict) -> dict:
    """The reader of one submission-only family: free, owned by the team that submitted the task."""
    path = get_path.removeprefix("/v3")
    endpoint_id = slug_id("dataforseo", path.removesuffix("/{id}"))
    desc = clean(op.get("description") or "")
    docs = DFS_DOCS.search(desc)
    row = {
        "id": endpoint_id,
        "platform": post["platform"],
        "kind": "utility",
        "method": "GET",
        "path": path,
        "name": f"Result of: {post.get('name') or post['id']}"[:60],
        "summary": ("Read the result of a task submitted with " + post["id"] + ". Free; only the "
                    "team that submitted the task can read it, for 30 days."),
        "input": {"pathParams": {"id": {
            "type": "string", "required": True,
            "note": "tasks[].id from the submission's answer",
            "example": "00000000-0000-0000-0000-000000000000"}}},
        "price": {"value": "0", "currency": "USD", "unit": "call",
                  "note": "DataForSEO does not bill task_get; the submission paid for the task"},
        # The answer's `cost` repeats the task's price, which the submission already settled.
        "settle": None,
        # a task_get answers 20000 only once its task is done; the async status words judge it
        "expect": None,
        "resource_ownership": {"requires": {"kind": f"poll:{endpoint_id}", "param": "id"}},
    }
    if docs:
        row["docs_url"] = docs.group(0).rstrip("',.").split("?")[0]
    return row


def dfs_submission(post: dict, reader_id: str) -> None:
    """Make a /task_post row an async submission whose tasks the submitting team owns."""
    post["expect"] = DFS_TASK_POSTED
    post["resource_ownership"] = {"produces": [{"kind": f"poll:{reader_id}", "path": "tasks.*.id"}]}
    post["async"] = {
        "id_from": "tasks.0.id",
        "poll": {"endpoint": reader_id, "param": {"in": "pathParams", "name": "id"}},
        "status": {"path": "tasks.0.status_code", "progress": DFS_TASK_PROGRESS,
                   "success": [20000], "failure": [], "billed_failure": DFS_TASK_FAILED},
        "result": {"path": "tasks.0.result", "ttl_note": "30 days"},
        "interval": 20,
    }


def ingest_dataforseo(refresh: bool) -> tuple[Path, dict]:
    raw = fetch(
        "https://raw.githubusercontent.com/dataforseo/OpenApiDocumentation/master/openapi_specification.yaml",
        "dataforseo_openapi.yaml", refresh=refresh,
    )
    spec = yaml.load(raw, Loader=_TolerantLoader)
    ops: dict[str, tuple[str, dict]] = {}
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method.lower() in ("get", "post", "put", "patch", "delete"):
                ops[path] = (method.upper(), op)
                break

    # one canonical call per operation: the sync `live` form when it exists, else `task_post`.
    families: dict[str, list[str]] = {}
    for path in ops:
        seg = path.strip("/").split("/")
        if seg[-1] in DFS_PLUMBING or "task_get" in seg or path.endswith("/html"):
            continue
        stem = "/".join(seg[: seg.index("live")]) if "live" in seg else (
            "/".join(seg[:-1]) if seg[-1] == "task_post" else path)
        families.setdefault(stem, []).append(path)
    # A task_post already listed beside its live twin was added on purpose (the cheaper Standard
    # queue); keep it, or a regeneration drops it and its reader.
    current = CATALOG / "dataforseo.extended.yaml"
    listed = {ep.get("path") for ep in (yaml.safe_load(current.read_text()) or {}).get("endpoints") or []
              } if current.is_file() else set()
    chosen: list[str] = []
    for paths in families.values():
        live = [p for p in paths if "/live" in p]
        kept = [p for p in paths if p.endswith("/task_post") and p.removeprefix("/v3") in listed]
        chosen += (live + kept) if live else paths

    skip = core_routes("dataforseo")
    endpoints = []
    for path in chosen:
        method, op = ops[path]
        if (method, path) in skip:
            continue
        seg = path.strip("/").split("/")
        platform = DFS_PLATFORM.get((seg[1], seg[2] if len(seg) > 2 else ""), "web")
        desc = clean(op.get("description") or "")
        docs = DFS_DOCS.search(desc)
        desc = re.split(r"\s*for more info please visit", desc)[0]
        summary = (re.split(r"(?<=[.!?])\s+", desc)[0] or op.get("operationId") or seg[-1]).strip()
        if not summary:
            summary = titlecase(seg[-1])
        entry = {
            "id": slug_id("dataforseo", path.replace("/v3/", "")),
            "platform": platform,
            "method": method,
            # base_url already ends in /v3 - a verbatim spec path would relay to /v3/v3/… (404).
            # Core files store /v3-less paths too.
            "path": path.removeprefix("/v3"),
            "summary": summary[:400],
        }
        # DataForSEO's spec has NO per-op summary/title field
        # — the only short handle is the CamelCase operationId ("GoogleOrganicLiveRegular"),
        # which de-camels into a serviceable display title.
        title = short_name(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", op.get("operationId") or ""), summary)
        if title:
            entry["name"] = title
        if docs:
            entry["docs_url"] = docs.group(0).rstrip("',.").split("?")[0]
        endpoints.append(entry)

    # A submission-only family needs its reader on the same key, or a paid task is unreadable.
    readers = []
    for post in endpoints:
        if not post["path"].endswith("/task_post"):
            continue
        stem = "/v3" + post["path"].removesuffix("task_post")
        get_path = next((stem + tail for tail in DFS_TASK_GET if stem + tail in ops), None)
        if get_path is not None:
            reader = dfs_task_get_row(post, get_path, ops[get_path][1])
            dfs_submission(post, reader["id"])
            readers.append(reader)
        elif post["path"] == "/on_page/task_post":
            post["expect"] = DFS_TASK_POSTED
            post["resource_ownership"] = {
                "produces": [{"kind": DFS_ON_PAGE_TASK, "path": "tasks.*.id"}]}
    endpoints += readers
    for entry in endpoints:
        if entry["path"] in DFS_ON_PAGE_READERS:
            if "{id}" in entry["path"]:
                entry.setdefault("input", {"pathParams": {"id": {
                    "type": "string", "required": True,
                    "note": "tasks[].id from dataforseo.on-page-task-post"}}})
            entry["resource_ownership"] = {"requires": {
                "kind": DFS_ON_PAGE_TASK, "param": "id",
                **({"in": "body"} if entry["method"] == "POST" else {})}}

    source = {
        "method": "openapi",
        "ingested": str(date.today()),
        "spec_urls": [
            "https://github.com/dataforseo/OpenApiDocumentation/blob/master/openapi_specification.yaml"
        ],
    }
    notes = [
        "",
        "Selection rule: one canonical call per operation. DataForSEO exposes most jobs three ways",
        "(sync `/live/...`, async `/task_post` + `/task_get`, plus a `/live/html` raw-HTML twin);",
        "the sync `live` form is kept when it exists, `task_post` only when it does not. Task-",
        "bookkeeping routes (tasks_ready, tasks_fixed, id_list, errors, task_get) and reference",
        "lookups (locations, languages, categories, available_filters) are omitted.",
        "`platform` is the system the data DESCRIBES (google, amazon, app-store, chatgpt…), not the",
        "API family; anything not tied to one engine is `web`. No per-endpoint price: DataForSEO's",
        "pricing is published per API family on a separate page, not in the spec.",
    ]
    return write_extended("dataforseo", source, endpoints, notes), {}


# Just One API's own x-platform-id values are marketing names ("douyin-tiktok-china"); normalise
# them onto the slugs the rest of the catalog already uses so a platform page shows every provider.
JOA_PLATFORM = {
    "douban-movie": "douban",
    "dewu-poizon": "dewu",
    "douyin-tiktok-china": "douyin",
    "douyin-e-commerce": "douyin-shop",
    "douyin-creator-marketplace-xingtu": "douyin-xingtu",
    "xiaohongshu-rednote": "xiaohongshu",
    "xiaohongshu-creator-marketplace-pugongying": "xiaohongshu-pugongying",
    "qq-huxuan-creator-marketplace": "qq-huxuan",
    "wechat-official-accounts": "wechat-mp",
    "taobao-and-tmall": "taobao",
    "xianyu-goofish": "xianyu",
    "jdcom": "jd",
    "twitter": "x",
    "social-media": "web",   # one cross-platform Chinese-web search endpoint
    "llm": "doubao",         # the family holds a single endpoint, Doubao's web answer
}


def _money(value: float) -> str:
    return format(Decimal(str(value)).normalize(), "f")


def ingest_justoneapi(refresh: bool) -> tuple[Path, dict]:
    sitemap = fetch("https://docs.justoneapi.com/en/sitemap.xml", "justoneapi_sitemap.xml",
                    refresh=refresh).decode()
    pages = sorted({
        m.group(1) for m in re.finditer(r"<loc>https://docs\.justoneapi\.com/en/api/([a-z0-9\-]+/[a-z0-9\-]+)</loc>", sitemap)
    })

    def load(rel: str) -> tuple[str, dict | None]:
        platform, endpoint = rel.split("/")
        try:
            blob = fetch(
                f"https://docs.justoneapi.com/openapi/{platform}/{endpoint}-en.json",
                f"justoneapi_{platform}__{endpoint}.json", refresh=refresh,
            )
            return rel, json.loads(blob)
        except Exception:  # noqa: BLE001 - one unreadable spec page must not stop the ingest
            return rel, None

    todo = [p for p in pages if not p.endswith("/")]
    print(f"  fetching {len(todo)} per-endpoint spec(s)…", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=8) as pool:
        specs = dict(pool.map(load, todo))

    skip = core_routes("justoneapi")
    # Dashboard prices are supplied explicitly by the operator.
    prices_file = pricing_evidence_file("justoneapi_prices.json")
    joa_prices: dict[str, float] = {}
    if prices_file.is_file():
        joa_prices = json.loads(prices_file.read_text()).get("prices", {})
    endpoints, missing = [], []
    for rel, spec in sorted(specs.items()):
        if not spec or not spec.get("paths"):
            missing.append(rel)
            continue
        family = rel.split("/")[0]
        tag_platform = next(
            (t.get("x-platform-id") for t in (spec.get("tags") or []) if t.get("x-platform-id")), None)
        raw = (tag_platform or family).replace("_", "-")
        platform = JOA_PLATFORM.get(family) or JOA_PLATFORM.get(raw) or raw
        for path, item in spec["paths"].items():
            for method, op in item.items():
                if method.lower() not in ("get", "post", "put", "patch", "delete"):
                    continue
                method = method.upper()
                if (method, path) in skip:
                    continue
                desc = clean(op.get("description") or op.get("summary")
                             or spec["info"].get("description") or "")
                summary = re.split(r"(?<=[.!?])\s+", desc)[0] if desc else spec["info"].get("title", rel)
                entry = {
                    "id": slug_id("justoneapi", path.replace("/api/", "")),
                    "platform": platform,
                    "method": method,
                    "path": path,
                    "summary": summary[:400],
                    "docs_url": f"https://docs.justoneapi.com/en/api/{rel}",
                }
                # per-op `summary` is Just One API's short label ("Best Sellers"); the per-file
                # info.title ("Amazon Best Sellers API (V1)") backs it up
                title = short_name(clean(op.get("summary") or "") or spec["info"].get("title", ""),
                                   summary)
                if title:
                    entry["name"] = title
                # The provenance and the success rule are the `defaults:` of justoneapi.yaml.
                price = joa_prices.get(path)
                if price is not None:
                    entry["price"] = {"value": _money(price), "currency": "CNY", "per": 1, "unit": "call",
                                      "note": "billed only on success (code 0); errors free"}
                else:
                    entry["provenance"] = None
                endpoints.append(entry)

    source = {
        "method": "per-endpoint openapi files linked from the docs sitemap",
        "ingested": str(date.today()),
        "spec_urls": [
            "https://docs.justoneapi.com/en/sitemap.xml",
            "https://docs.justoneapi.com/openapi/<platform>/<endpoint>-en.json",
        ],
    }
    notes = [
        "",
        "Just One API publishes no combined spec; every documented endpoint has its own OpenAPI file",
        "at /openapi/<platform>/<endpoint>-en.json, enumerated here from the English sitemap.",
        "`platform` comes from the spec's own x-platform-id tag, falling back to the docs URL segment.",
        "Endpoints whose docs page carries a `-deprecated` slug are kept — the provider still serves",
        "them — and are visible as such in the id. Prices come from the operator-supplied pricing evidence,",
        "a hand-exported snapshot of the logged-in dashboard's Pricing page (CNY per successful request);",
        "an endpoint without a cost was absent from that export (e.g. not activated for the account).",
    ]
    if missing:
        notes.append(f"{len(missing)} doc page(s) had no fetchable spec and were skipped.")
    return write_extended("justoneapi", source, endpoints, notes), {"missing": len(missing)}


def core_body_models(provider: str, method: str, path: str) -> set[str]:
    """Fixed body.model values curated in core for one shared generation route."""
    core = CATALOG / f"{provider}.yaml"
    if not core.is_file():
        return set()
    doc = yaml.safe_load(core.read_text()) or {}
    models: set[str] = set()
    for ep in doc.get("endpoints") or []:
        if str(ep.get("method") or "").upper() != method or ep.get("path") != path:
            continue
        model = (((ep.get("input") or {}).get("body") or {}).get("model") or {})
        values = model.get("enum") or []
        if len(values) == 1:
            models.add(str(values[0]))
    return models


# Bumped by hand when the rate card is re-read, so a re-run with no price change is byte-identical.
OPENROUTER_CHECKED = "2026-12-21"


def _openrouter_price(model: dict) -> dict:
    """A generated row's v2 cost keys, written against the `defaults:` of openrouter.yaml: the
    terminal usage.cost settle is inherited; the price and its rate-card provenance are today's."""
    model_id = str(model["id"])
    skus = model.get("pricing_skus") or {}
    unsupported = (
        "video_tokens", "cents_per_image_input", "cents_per_megapixel_second", "reference_images",
    )
    if any(str(name).startswith(unsupported) for name in skus):
        return {
            "price": {"value": None, "note": "The rate card bills a token, image-input, reference-image or megapixel-second meter the request cannot bound, so treg's key does not serve this tool; a team's own OpenRouter key does."},
            "provenance": {"source": "rate_card_api", "source_url": "https://openrouter.ai/api/v1/videos/models",
                           "checked": OPENROUTER_CHECKED, "confidence": "unknown"},
            "settle": None,
        }
    durations = [int(v) for v in (model.get("supported_durations") or []) if isinstance(v, int)]
    duration_max = max(durations, default=30)
    grouped: dict[tuple, dict] = {}
    maxima: list[float] = []
    minimum = 0.0
    for sku, raw in sorted(skus.items()):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if str(sku).startswith("minimum_cents_per_generation"):
            minimum = max(minimum, value / 100)
            continue
        if str(sku).startswith("cents_per_"):
            value /= 100
        when: dict[str, object] = {"body.model": model_id}
        row: dict[str, object] = {"when": when, "value": value}
        if sku == "generate":
            maxima.append(value)
        else:
            resolution = next((r for r in (model.get("supported_resolutions") or [])
                               if str(r).lower() in str(sku).lower()), None)
            if resolution:
                when["body.resolution"] = resolution
            if "with_audio" in str(sku) and "without_audio" not in str(sku):
                when["body.generate_audio"] = True
            elif "without_audio" in str(sku):
                when["body.generate_audio"] = False
            row["times"] = "body.duration"
            maxima.append(value * duration_max)
        key = (tuple(sorted(when.items())), row.get("times"))
        previous = grouped.get(key)
        if previous is None or float(previous["value"]) < value:
            grouped[key] = row
    rows = list(grouped.values())
    rows.sort(key=lambda row: (-len(row["when"]), sorted(row["when"].items())))
    upper = max([minimum, *maxima], default=0.0)
    table = [{"when": [{"path": k, "op": "equals", "value": v} for k, v in row["when"].items()],
              "value": _money(row["value"]), **({"times": row["times"]} if "times" in row else {})}
             for row in rows or [{"when": {"body.model": model_id}, "value": 0.0}]]
    return {"price": {
        "table": table,
        "fallback": {
            "value": _money(round(upper + 0.000000001, 9)),
            "note": "A request no row prices reserves the model's longest clip at its highest rate.",
        },
        "currency": "USD",
        "note": "Rows quote the provider's rate card; where several of its prices share one request shape, the row holds the highest. The matched row is reserved and the terminal usage.cost settles, including any minimum or fee the rate card leaves out.",
    }, "provenance": {"source": "rate_card_api", "source_url": "https://openrouter.ai/api/v1/videos/models",
                      "checked": OPENROUTER_CHECKED, "confidence": "documented"}}


def _openrouter_media(body: dict, model: dict) -> None:
    """Map model modalities onto the two media arrays accepted by POST /videos."""
    if not any(k in model for k in ("input_modalities", "required_input_modalities", "supported_frame_images")):
        return
    if model["id"] == "heygen/avatar-iv" and "provider" in body:
        # The reviewed voice passthrough can substitute for the otherwise required audio track.
        return
    required = set(model.get("required_input_modalities") or [])
    inputs = {item["type"]: item for item in model.get("input_modalities") or []}
    roles = (inputs.get("image", {}).get("supported_inputs") or {}).get("role") or {}
    frames = model.get("supported_frame_images") or roles.get("values") or []
    if model.get("required_input_modalities") is not None:
        # Aleph's video-edit contract requires instructions even though only video is marked required.
        body["prompt"]["required"] = "text" in required or model["id"] == "runway/aleph-2"

    def reference(kind: str) -> dict:
        key = f"{kind}_url"
        return {"type": key, key: {"url": f"<{kind} URL>"}}

    if frames:
        field = {"type": "array", "items": {"type": "object"}, "required": "image" in required,
                 "note": "Send {type: image_url, image_url: {url}, frame_type} at most once per frame. "
                         "Set frame_type to " + " or ".join(frames) + "."}
        if field["required"]:
            field["example"] = [{**reference("image"), "frame_type": frames[0]}]
        body["frame_images"] = field
    else:
        body.pop("frame_images", None)

    media = (inputs.keys() | required) & {"image", "video", "audio"}
    if frames and ("image" in required or media == {"image"}):
        media.discard("image")
    if not media:
        body.pop("input_references", None)
        return
    needed = sorted(required & media)
    note = "Use " + " or ".join(f"{{type: {k}_url, {k}_url: {{url}}}}" for k in sorted(media)) + "."
    if model["id"] in {"heygen/heygen-avatar-6", "heygen/heygen-avatar-6-turbo"}:
        note += " Include an audio track and at least one photo or video of the speaker."
        needed = ["image", "audio"]
    elif needed and len(media) > 1:
        note += " Include " + " and ".join(needed) + "."
    refs = {"type": "array", "items": {"type": "object"}, "required": bool(needed), "note": note}
    if needed:
        refs["example"] = [reference(kind) for kind in needed]
    body["input_references"] = refs


def _openrouter_refuse_continuation(ep: dict) -> None:
    """OpenRouter continues a `previous_job_id` job of any team on treg's shared account, so treg's
    key refuses the field. Applied after the carry, which would otherwise restore an older input."""
    body = ep["input"]["body"]
    body["previous_job_id"] = {
        "type": "string", "required": False,
        "note": "Continues a completed job of the same account; refused on treg's key, where the account is shared.",
    }
    ep["platform_request"] = {"headers.x-api-key": None, "body.previous_job_id": None}


def keep_retired(provider: str, endpoints: list[dict], note: str) -> list[str]:
    """Rows the last ingest wrote that the provider no longer lists stay as retired tombstones, so a
    caller still holding the id gets the catalog's 410 instead of an unknown tool. Appends them to
    `endpoints` and returns their ids."""
    old_file = CATALOG / f"{provider}.extended.yaml"
    old = (yaml.safe_load(old_file.read_text()) or {}).get("endpoints") or [] if old_file.is_file() else []
    live = {ep["id"] for ep in endpoints}
    kept = []
    for prev in old:
        if prev["id"] in live:
            continue
        row = {"id": prev["id"], "status": "retired",
               "status_note": prev.get("status_note") if prev.get("status") else note}
        row.update({k: v for k, v in prev.items() if k not in row})
        endpoints.append(row)
        kept.append(row["id"])
    return kept


def ingest_openrouter(refresh: bool) -> tuple[Path, dict]:
    url = "https://openrouter.ai/api/v1/videos/models"
    models = json.loads(fetch(url, "openrouter_video_models.json", refresh=refresh))["data"]
    endpoints = []
    models_by_id = {}
    curated_models = core_body_models("openrouter", "POST", "/videos")
    for model in sorted(models, key=lambda row: str(row.get("id") or "")):
        model_id = str(model.get("id") or "").strip()
        if not model_id or model_id in curated_models:
            continue
        durations = [int(v) for v in (model.get("supported_durations") or []) if isinstance(v, int)]
        resolutions = [str(v) for v in (model.get("supported_resolutions") or [])]
        body = {
            "model": {"type": "string", "required": True, "enum": [model_id], "example": model_id},
            "prompt": {"type": "string", "required": True, "example": "A paper boat crosses a quiet pond at sunrise."},
            "duration": {"type": "integer", "required": False, "default": min(durations, default=5),
                         "max": max(durations, default=30)},
        }
        if durations:
            body["duration"]["enum"] = durations
        if resolutions:
            body["resolution"] = {"type": "string", "required": False,
                                  "default": resolutions[0], "enum": resolutions}
        if model.get("supported_aspect_ratios"):
            ratios = [str(v) for v in model["supported_aspect_ratios"]]
            body["aspect_ratio"] = {"type": "string", "required": False,
                                    "default": ratios[0], "enum": ratios}
        sku_names = [str(name) for name in (model.get("pricing_skus") or {})]
        if isinstance(model.get("generate_audio"), bool) or any("_audio" in name for name in sku_names):
            body["generate_audio"] = {"type": "boolean", "required": False,
                                      "default": bool(model.get("generate_audio", False))}
        ep = {
            "id": slug_id("openrouter", model_id),
            "platform": "video-gen",
            "domain": "models",
            "method": "POST",
            "path": "/videos",
            "name": str(model.get("name") or model_id)[:60],
            "summary": clean(
                str(model.get("description") or f"Generate video with {model_id}.")
            ).replace("\N{EM DASH}", "-")[:400],
            "input": {"body": body, "bodyType": "json"},
            **_openrouter_price(model),
            "docs_url": f"https://openrouter.ai/{model_id}",
        }
        endpoints.append(ep)
        models_by_id[ep["id"]] = model
    fresh = {ep["id"]: {k: ep[k] for k in ("price", "provenance", "settle") if k in ep} for ep in endpoints}
    fresh_body = {ep["id"]: (ep.get("input") or {}).get("body") or {} for ep in endpoints}

    def after_carry(ep: dict) -> None:
        # Every generated price is the live rate card's, so it replaces the carried one; a price
        # reviewed by hand belongs in core openrouter.yaml.
        if ep["id"] in fresh:
            for key in ("price", "provenance", "settle"):
                ep.pop(key, None)
            ep.update(fresh[ep["id"]])
            # The price table names the rate card's current values, so the carried input takes
            # its enums and new fields while keeping hand-written notes and requirements.
            body = ep.setdefault("input", {}).setdefault("body", {})
            for name, spec in fresh_body[ep["id"]].items():
                if name not in body:
                    body[name] = spec
                elif name == "duration":
                    body[name].update(default=spec["default"], max=spec["max"])
                    if "enum" in spec:
                        body[name]["enum"] = spec["enum"]
                    else:
                        body[name].pop("enum", None)
                elif "enum" in spec and isinstance(body[name], dict):
                    body[name]["enum"] = spec["enum"]
            _openrouter_media(body, models_by_id[ep["id"]])
        else:
            ep.setdefault("platform", "video-gen")
        _openrouter_refuse_continuation(ep)

    retired = keep_retired("openrouter", endpoints,
                           "OpenRouter no longer serves this model; a call answers 404 No endpoints found.")
    source = {"spec_urls": [url], "ingested": OPENROUTER_CHECKED}
    out = write_extended("openrouter", source, endpoints, [
        "Generated from the live video model rate card. Each row fixes one model on POST /videos.",
        "pricing_skus become a first-match reserve table; terminal usage.cost remains authoritative.",
    ], carry_capability=False, after_carry=after_carry)
    return out, {"models": len(endpoints) - len(retired), "retired": len(retired)}


def _replicate_schema(model: dict) -> dict:
    schema = (((model.get("latest_version") or {}).get("openapi_schema") or {})
              .get("components", {}).get("schemas", {}).get("Input", {}))
    required = set(schema.get("required") or [])
    properties = {}
    for name, raw in sorted((schema.get("properties") or {}).items(),
                            key=lambda item: (item[1].get("x-order", 9999), item[0])):
        field = {key: raw[key] for key in ("type", "description", "default", "minimum", "maximum", "enum")
                 if key in raw}
        if "description" in field:
            field["note"] = field.pop("description")
        if "minimum" in field:
            field["min"] = field.pop("minimum")
        if "maximum" in field:
            field["max"] = field.pop("maximum")
        field["required"] = name in required
        properties[name] = field
    return {"type": "object", "required": True, "properties": properties}


def ingest_replicate(refresh: bool) -> tuple[Path, dict]:
    token = os.environ.get("REPLICATE_API_TOKEN", "").strip()
    if not token:
        raise SystemExit("replicate ingest requires REPLICATE_API_TOKEN")
    headers = {"Authorization": f"Bearer {token}"}
    ingested = "2026-09-01"
    collections: dict[tuple[str, str], tuple[dict, set[str]]] = {}
    urls = []
    for slug in ("text-to-image", "text-to-video", "image-to-video"):
        url = f"https://api.replicate.com/v1/collections/{slug}"
        urls.append(url)
        data = json.loads(fetch(url, f"replicate_{slug}.json", refresh=refresh, headers=headers))
        for model in data.get("models") or []:
            if not model.get("is_official"):
                continue
            key = (str(model.get("owner") or ""), str(model.get("name") or ""))
            if not all(key):
                continue
            collections.setdefault(key, (model, set()))[1].add(slug)
    skip = core_routes("replicate")
    endpoints = []
    for (owner, name), (model, groups) in sorted(collections.items()):
        path = f"/models/{owner}/{name}/predictions"
        if ("POST", path) in skip:
            continue
        platform = "video-gen" if groups & {"text-to-video", "image-to-video"} else "image-gen"
        docs_url = str(model.get("url") or f"https://replicate.com/{owner}/{name}")
        ep = {
            "id": slug_id("replicate", f"{owner}/{name}"),
            "platform": platform,
            "domain": "models",
            "method": "POST",
            "path": path,
            "name": f"{owner}/{name}"[:60],
            "summary": clean(str(model.get("description") or f"Run the official {owner}/{name} model."))[:400],
            "input": {"body": {"input": _replicate_schema(model)}, "bodyType": "json"},
            "price": {"value": None,
                      "note": "Replicate does not expose this model's price in the collection API; the generated row is BYOK-only."},
            "provenance": {"source": "docs", "source_url": docs_url, "checked": ingested, "confidence": "unknown"},
            "docs_url": docs_url,
        }
        endpoints.append(ep)
    out = write_extended("replicate", {"spec_urls": urls, "ingested": ingested}, endpoints, [
        "Generated from Replicate's maintained text-to-image, text-to-video, and image-to-video collections.",
        "Only official models are included. Input fields come from latest_version.openapi_schema.",
        "Generated rows intentionally carry no price; an unpriced row is BYOK-only.",
    ], carry_capability=False)
    return out, {"models": len(endpoints)}



# AnyAPI's SKU prefix -> treg platform slug. Absent = the prefix is already a platform slug.
# The left-hand side is the first dotted segment of an AnyAPI SKU id (`twitter.profile`).
ANYAPI_PLATFORM = {
    "twitter": "x",
    "rednote": "xiaohongshu",
    "appstore": "app-store",
    "playstore": "google-play",
    "maps": "google",
    "tiktok_shop": "tiktok-shop",
    "google_ads": "google-ads",
    "google_shopping": "google",
    "google_finance": "stocks",
    "yahoo_finance": "stocks",
    "coinmarketcap": "crypto",
    "dexscreener": "crypto",
    "web": "web",
    # AI answer engines already have a shelf.
    "chatgpt": "ai-search", "gemini": "ai-search", "perplexity": "ai-search",
    # people/company enrichment shelves
    "company": "companies", "person": "people", "social": "people",
}

# Excluded from the listing by AnyAPI. Mostly an explicit id list, because the excluded set does
# not line up with SKU prefixes; three families do, and are excluded by prefix.
#
# `seo.`, `ahrefs.` and `semrush.` are AnyAPI's resale of SEO tooling - keyword volume,
# ranked keywords, domain overviews, backlinks. Every shelf they would land on in this repo
# (google.keywords.*, google.domain.*, web.backlinks.*) is already held by the primary vendor
# of that data, dataforseo, semrush, seranking, serpstat, spyfu and ahrefs among them, so a
# reseller row there adds a dearer copy of a price a buyer can already compare. AnyAPI does
# not list them.
ANYAPI_EXCLUDE_PREFIX = ("apollo.", "seo.", "ahrefs.", "semrush.")
ANYAPI_EXCLUDE = frozenset({
    "company_enrichment.lusha", "company_enrichment.crustdata_v3", "company_enrichment.prospeo",
    "company_enrichment.peopledatalabs", "company_search.ai_ark", "company_search.crustdata_v3",
    "company_search.quickenrich", "company_search.prospeo", "company_search.fullenrich",
    "company_search.peopledatalabs", "company_search.theirstack", "email_finding.dropleads",
    "email_finding.hunter_count", "email.verify", "email.find", "email_finding.icypeas",
    "email_finding.zerobounce", "email_finding.quickenrich", "email_finding.hunter_domain",
    "email_verification.allegrow", "email_verification.bounceban", "email_verification.icypeas",
    "email_finding.zerobounce_domain", "email_verification.zerobounce_activity",
    "email_verification.zerobounce", "job_search.theirstack", "mobile_phone.leadmagic",
    "people_search.crustdata_v3", "people_search.ai_ark", "mobile_phone.ai_ark",
    "people_search.fullenrich", "people_search.peopledatalabs", "people_search.quickenrich",
    "people_search.lusha", "people_search.prospeo", "people_search.quickenrich_company",
    "person_enrichment.fullenrich_bulk", "person_enrichment.aviato",
    "person_enrichment.bettercontact", "person_enrichment.lusha",
    "person_enrichment.fullenrich_reverse_email", "person_enrichment.prospeo",
    "person_enrichment.peopledatalabs", "person_enrichment.quickenrich",
    "technographics.theirstack",
})

# Two SKUs held back because neither of their sources answers the canonical example:
# socialcrawl returns HTTP 503 "instagram is temporarily unavailable" and scraper.tech returns
# not-found on the canonical example. Listing them would put two endpoints that return nothing on
# a public shelf and fail our own verify pass. This is about whether an answer comes back, not
# about price. Re-ingest them once either source serves the canonical example again.
ANYAPI_EXCLUDE_DEAD = frozenset({
    "instagram.followers", "instagram.following",
})

# PLATFORMS THE EXTENDED TIER LISTS. Every other platform's rows are dropped.
#
# The line is a measured break in AnyAPI's own production request volume, not a chosen
# threshold: the rows below that break are rarely called, and listing an endpoint
# nobody calls costs a reader attention and costs us a verify pass, so the tail is not listed.
#
# The first six are the same platforms anyapi.yaml curates in core; the last four are the next
# busiest. Re-measure and re-run if the traffic shape changes.
ANYAPI_KEEP_PLATFORMS = frozenset({
    "tiktok", "linkedin", "facebook", "google", "x", "instagram",
    "reddit", "youtube", "web", "tiktok-shop",
})

# Routing controls, not data inputs: they change which source serves and what it costs, never the
# shape of the answer. Carrying them into every one of 300+ entries would bury the real parameters.
ANYAPI_SKIP_PARAMS = {"preferLatencyUnderMs", "requireCursor", "requireSinglePage"}

ANYAPI_RATE_CARD = "https://api.getanyapi.com/v1/apis?limit=1000"
ANYAPI_OPENAPI = "https://api.getanyapi.com/openapi.json"
# Bumped by hand when the rate card is re-read, so a re-run with no price change is byte-identical.
ANYAPI_CHECKED = "2026-10-02"

# Measured pricing evidence is supplied by the operator, outside the public checkout.
_ANYAPI_MEASURED: dict[str, dict] | None = None

# CORE-TIER SHELF ROWS WHOSE SOURCES CHARGE DIFFERENT PRICES FOR THE SAME RESULT COUNT.
#
# For these the p90 measures lane spread, not work done, so it is not the price a buyer will pay.
# A blended percentile can overstate the cheapest advertised source for the same result count.
#
# So these rows list the CHEAPEST ADVERTISED price instead - `pricing.from.maxUsd`, the cheapest
# source's price at the input maximum - and keep `source: rate_card_api`, because that is what the
# number now is. They UNDER-reserve by design: a rescue on a dearer source settles above the
# listing, which domain/money/settlement.py:133-134 accepts and reports in reconcile, and
# `costUsd` (the settle default in anyapi.yaml) is what actually settles either way.
#
# This applies ONLY to core rows on the comparison shelf. Extended rows are not shelf-ranked, so a
# lower number there would be a smaller reserve with no upside. It also does NOT apply to a
# single-source per-result row like linkedin.company_employees or linkedin.jobs, where the price at
# the input maximum is HIGHER than the measured p90 and switching would raise the shelf price.
ANYAPI_CORE_ROWS_PRICED_AT_CHEAPEST_SOURCE = {
    "maps.search",
    "maps.place",
    "maps.reviews",
    "twitter.profile",
    "twitter.replies",
}


def _anyapi_measured() -> dict[str, dict]:
    global _ANYAPI_MEASURED
    if _ANYAPI_MEASURED is None:
        path = pricing_evidence_file("anyapi_measured_charges.json")
        _ANYAPI_MEASURED = json.loads(path.read_text()).get("skus", {})
    return _ANYAPI_MEASURED


def _anyapi_input(schema: dict, example: dict) -> dict:
    """AnyAPI publishes one strict JSON Schema per SKU; carry it across verbatim minus the
    routing controls, so a generated `test_request` is built from the vendor's own examples. AnyAPI
    takes the shared `fields` query parameter as one comma-separated value, so a list is joined."""
    required = set(schema.get("required") or [])
    body = {}
    for name, spec in (schema.get("properties") or {}).items():
        if name in ANYAPI_SKIP_PARAMS or not isinstance(spec, dict):
            continue
        field = {"type": spec.get("type", "string"), "required": name in required}
        note = clean(str(spec.get("description") or ""))
        if note:
            field["note"] = note[:300]
        for src, dst in (("default", "default"), ("minimum", "min"), ("maximum", "max"),
                         ("enum", "enum")):
            if src in spec:
                field[dst] = spec[src]
        if name in example:
            field["example"] = example[name]
        body[name] = field
    return {"body": body, "bodyType": "json", "queryArrayEncoding": "comma"}


def _anyapi_price(api: dict) -> dict:
    """What a caller really pays for one request: the p90 of AnyAPI's own measured charges, as the
    row's `price` and `provenance`; the reported settle on `costUsd` is the `defaults:` of anyapi.yaml.

    `price.value` is the 90th percentile of every charge AnyAPI billed for this SKU over the
    trailing 60 days (ANYAPI_MEASURED_FILE), so the shelf price is what nine calls in ten settle at
    or below. That replaces the rate card's `pricing.from.maxUsd` - the CHEAPEST source's price at
    the input maximum - which is wrong in both directions wherever the ledger can check it: it
    reads far LOW on a multi-source SKU whose cheap source rarely wins (ebay.search lists $0.0005
    against a $0.03795 median real charge), far HIGH on a per-result SKU nobody calls at the input
    maximum (instagram.hashtag_analytics lists $0.0385 against a $0.00297 p90), and it drifts every
    time a source is quarantined and `pricing.from` recomputes. `maxUsd` is still the fallback for
    a SKU with fewer than 5 charged calls in the window, where there is nothing to measure,
    and for the named ANYAPI_CORE_ROWS_PRICED_AT_CHEAPEST_SOURCE, where the p90 measures
    which source won rather than how much work the call did.

    A p90 is deliberately NOT a ceiling. About one call in ten settles above the reserve, which
    domain/money/settlement.py already designs for: the charge may exceed the reserve, the ledger
    takes the difference from the balance, and the next reserve is the gate. Measured across the
    same 60 days under the OLD, much-worse prices, that overrun was $18.66 on $695.05 settled -
    2.7%. The listing prices for the buyer comparing shelves, not for the reserve.

    A measured price is clamped to `failoverMaxUsd` at BOTH ends. The floor is _anyapi_flat_floor
    below. The ceiling is the dearest source's price at the input maximum, so no request can settle
    above it: a p90 that lands higher is quoting a source AnyAPI has since withdrawn, and the row
    would otherwise say "$0.0036 ... up to a $0.0012 ceiling" in one sentence. That was 21 of the
    201 rows in an earlier revision of this branch, the worst at 3x its own ceiling.

    `source: observed` is this catalog's own word for a price seen being billed rather than read
    off a page (domain/catalog/store.COST_SOURCES); the rate-card fallback keeps `rate_card_api`.
    Every row settles on `costUsd` either way: it is the only number that knows which source served
    and how many rows came back.
    """
    measured = (None if api["id"] in ANYAPI_CORE_ROWS_PRICED_AT_CHEAPEST_SOURCE
                else _anyapi_measured().get(api["id"]))
    price = measured["p90_usd"] if measured else api["pricing"]["from"]["maxUsd"]
    if measured:
        price = max(price, _anyapi_flat_floor(api))
        price = min(price, api["pricing"].get("failoverMaxUsd") or price)
    return {
        "price": {"value": _money(price), "currency": "USD", "unit": "call",
                  "note": anyapi_cost_note(len(api.get("lanes") or []), api["pricing"]["failoverMaxUsd"])},
        "provenance": {"source": "observed" if measured else "rate_card_api",
                       "source_url": f"https://api.getanyapi.com/v1/apis/{api['id']}",
                       "checked": ANYAPI_CHECKED, "confidence": "verified"},
    }


def _anyapi_flat_floor(api: dict) -> float:
    """Today's true per-call floor for a FLAT-priced SKU, or 0 when there is no such floor.

    A measured p90 is a statistic over the trailing 60 days, so it can sit BELOW the price the
    catalog charges today: when a source is retired or quarantined, `pricing.from` recomputes
    upward and every historical charge was cheaper than anything now on offer. Measured against
    the live rate card, that is 13 rows, all at exactly 1.20x - one supplier's $0.001 lane went
    away and $0.0012 is now the cheapest anyone can pay (tiktok.profile, and the weibo, zhihu and
    douyin families). A ledger run caught it on tiktok.profile: claimed $0.001, metered $0.0012.

    Only `model: flat` qualifies. On a per-result SKU `pricing.from.maxUsd` is the price at the
    INPUT MAXIMUM rather than a floor - instagram.hashtag_analytics advertises $0.0385 against a
    $0.00297 p90 - so clamping to it there would reinstate exactly the overstatement the measured
    prices exist to remove.
    """
    pricing = (api.get("pricing") or {}).get("from") or {}
    return pricing.get("maxUsd", 0.0) if pricing.get("model") == "flat" else 0.0


def anyapi_cost_note(lanes: int, ceiling: float) -> str:
    """The row's `price.note`: how far a failover can take one charge, what settles it, how a
    caller caps it, and that a miss is billed (the `bill` default in anyapi.yaml). A caller reads it; how the listed price was measured stays in `_anyapi_price`.
    The hand-curated core rows in anyapi.yaml use the same sentences."""
    serve = (f"{lanes} sources serve this, cheapest first; a failed attempt retries on the next, up "
             f"to ${ceiling:g} at the dearest." if lanes > 1 else
             f"One source serves this, at up to ${ceiling:g} a call.")
    return (f"{serve} The charge follows the answer's `costUsd`, not the listed price. Send "
            "X-Treg-Route-Max-Cost to refuse any source dearer than your ceiling. A not-found or "
            "empty answer is billed too, at its own `costUsd`.")


def ingest_anyapi(refresh: bool = False):
    """Every AnyAPI SKU on a kept platform, except those curated in core and those AnyAPI excludes.

    Two sources, both the vendor's own: the OpenAPI document for request shapes (public, no key)
    and the rate card for prices (needs any AnyAPI key in `ANYAPI_API_KEY` — `POST
    https://api.getanyapi.com/agent/signup` mints a free one with no account).
    """
    key = os.environ.get("ANYAPI_API_KEY", "")
    if not key:
        raise SystemExit("anyapi: set ANYAPI_API_KEY (POST /agent/signup returns a free one)")
    spec = json.loads(fetch(ANYAPI_OPENAPI, "anyapi_openapi.json", refresh=refresh))
    catalog = json.loads(fetch(ANYAPI_RATE_CARD, "anyapi_rate_card.json", refresh=refresh,
                               headers={"X-API-Key": key}))["apis"]
    skip = core_routes("anyapi")
    endpoints, unknown_platform = [], set()
    for api in sorted(catalog, key=lambda a: a["id"]):
        sku = api["id"]
        if (sku in ANYAPI_EXCLUDE or sku in ANYAPI_EXCLUDE_DEAD
                or sku.startswith(ANYAPI_EXCLUDE_PREFIX)):
            continue
        path = api["path"]
        if (api["method"].upper(), path) in skip:
            continue
        op = ((spec.get("paths") or {}).get(path) or {}).get(api["method"].lower())
        if not op:
            continue
        content = (op.get("requestBody") or {}).get("content", {}).get("application/json", {})
        example = content.get("example") or {}
        prefix = sku.split(".")[0]
        platform = ANYAPI_PLATFORM.get(prefix, prefix)
        if platform not in ANYAPI_KEEP_PLATFORMS:
            continue
        ep = {
            "id": f"anyapi.{sku}",
            "platform": platform,
            "domain": sku.split(".", 1)[1].split("_")[0],
            "method": api["method"].upper(),
            "path": path,
            "name": clean(api["name"])[:60],
            "summary": clean(api["description"])[:400],
            "input": _anyapi_input(content.get("schema") or {}, example),
            **_anyapi_price(api),
            # One public page per SKU: live price, source routing and measured 30-day uptime.
            "docs_url": ("https://getanyapi.com/api/"
                         f"{prefix.replace('_', '-')}/{sku.split('.', 1)[1].replace('_', '-')}"),
        }
        # No `test_request` here: a freshly ingested entry has never been called, and the vendor's
        # own example values already ride on each input field for the verify pass to build one from.
        endpoints.append(ep)
        unknown_platform.add(platform)
    source = {"method": "openapi + provider rate card", "ingested": ANYAPI_CHECKED,
              "spec_urls": [ANYAPI_OPENAPI, ANYAPI_RATE_CARD]}
    out = write_extended("anyapi", source, endpoints, [
        "Every SKU AnyAPI publishes on its ten busiest platforms, minus the routes curated in",
        "anyapi.yaml and the SKUs AnyAPI excludes from this listing (ANYAPI_KEEP_PLATFORMS and",
        "ANYAPI_EXCLUDE in scripts/catalog_ingest.py).",
        "Prices are MEASURED: price.value is the p90 of what AnyAPI actually billed for that SKU",
        "over the 60 days to the ingest date (operator-supplied pricing evidence), so it is",
        "what nine calls in ten settle at or below rather than the cheapest source's list price. A",
        "SKU with too few charged calls to measure keeps the rate card's cheapest-source price",
        "(provenance.source: rate_card_api vs observed). One call in ten settles ABOVE the reserve",
        "by design; every response reports its exact charge as costUsd, which the settle default in",
        "anyapi.yaml settles on. price.note tells the caller the failover ceiling and how to cap it.",
    ], carry_capability=True, carry_input=False, fresh_price_note=True)
    return out, {"endpoints": len(endpoints)}


# Scrappa publishes one OpenAPI 3.1 spec for its whole surface. Each operation carries
# `x-credits: {min, max, rule}`, the credits one successful request bills; a range means the charge
# follows the request (pages fetched, an optional proxy). The core file's `defaults:` supply the
# provenance, the "failed requests are free" bill rule and the settle on the X-Credits-Charged header.
SCRAPPA_SPEC = "https://scrappa.co/api/docs/openapi.json"
# Spec path segments that are the caller's own account or the vendor's plumbing, never data.
SCRAPPA_OWN_ACCOUNT = {"account", "auth", "zapier", "scrappa"}
# The first path segment is the data source; these fold several segments into one existing platform.
SCRAPPA_PLATFORM = {"x-twitter": "x", "maps": "google", "flights": "google", "search": "google",
                    "search-light": "google", "search-advanced": "google", "search-ai-overview": "google",
                    "images": "google", "google-play": "google-play"}


def scrappa_platform(segment: str, platforms: set[str]) -> str | None:
    """The shared-taxonomy platform a path segment's data is ABOUT, or None when the taxonomy has none."""
    if segment in SCRAPPA_PLATFORM:
        return SCRAPPA_PLATFORM[segment]
    slug = segment.replace("_", "-")
    if slug in platforms:
        return slug
    if slug.startswith("google-play"):
        return "google-play"
    if slug.startswith("google-"):
        return "google"
    return None


def _scrappa_type(schema: dict) -> str:
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "string")
    return kind if kind in ("string", "integer", "number", "boolean", "array") else "string"


def _scrappa_enum(values: list, kind: str) -> list | None:
    """The spec's enum in the parameter's own type; None when a value does not fit it (the spec
    writes some integer enums as strings)."""
    out = []
    for v in values:
        if v is None:
            continue
        if kind in ("integer", "number"):
            if isinstance(v, bool):
                return None
            try:
                num = float(v)
            except (TypeError, ValueError):
                return None
            if kind == "integer":
                if not num.is_integer():
                    return None
                num = int(num)
            out.append(num)
        elif kind == "boolean":
            if not isinstance(v, bool):
                return None
            out.append(v)
        else:
            out.append(str(v))
    return out or None


def _scrappa_param_type(schema: dict) -> dict:
    kind = _scrappa_type(schema)
    if kind != "array":
        spec: dict = {"type": kind}
        enum = _scrappa_enum(schema.get("enum") or [], kind)
        if enum:
            spec["enum"] = enum
        return spec
    items_schema = schema.get("items") or {}
    inner = _scrappa_type(items_schema)
    items: dict = {"type": "string" if inner == "array" else inner}
    enum = _scrappa_enum(items_schema.get("enum") or schema.get("enum") or [], items["type"])
    if enum:
        items["enum"] = enum
    return {"type": "array", "items": items}


def _scrappa_params(op: dict) -> dict:
    out: dict[str, dict] = {}
    for q in op.get("parameters") or []:
        where = {"query": "queryParams", "path": "pathParams"}.get(q.get("in"))
        if where is None:
            continue
        schema = q.get("schema") or {}
        typed = _scrappa_param_type(schema)
        spec: dict = {"type": typed["type"], "required": bool(q.get("required"))}
        if "items" in typed:
            spec["items"] = typed["items"]
        note = clean(q.get("description") or "")
        if note:
            spec["note"] = note[:240]
        if "enum" in typed:
            spec["enum"] = typed["enum"]
        if q.get("example") is not None and not isinstance(q["example"], (dict, list)):
            spec["example"] = q["example"]
        out.setdefault(where, {})[q["name"].rstrip("[]")] = spec
    return out


def ingest_scrappa(refresh: bool) -> tuple[Path, dict]:
    spec = json.loads(fetch(SCRAPPA_SPEC, "scrappa_openapi.json", refresh=refresh))
    platforms = set(yaml.safe_load((CATALOG / "capabilities.yaml").read_text())["platforms"])
    skip = core_routes("scrappa")
    endpoints, excluded = [], {"own account": 0, "request body": 0, "no taxonomy platform": 0}
    unmapped: dict[str, int] = {}
    for path, item in spec["paths"].items():
        segment = path.strip("/").split("/")[0]
        for method, op in item.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete"):
                continue
            method = method.upper()
            if (method, path) in skip:
                continue
            if segment in SCRAPPA_OWN_ACCOUNT:
                excluded["own account"] += 1
                continue
            if method != "GET":
                excluded["request body"] += 1  # a body needs a per-route request schema; none is ingested
                continue
            platform = scrappa_platform(segment, platforms)
            if platform is None:
                excluded["no taxonomy platform"] += 1
                unmapped[segment] = unmapped.get(segment, 0) + 1
                continue
            summary = clean(op.get("summary") or "")
            desc = clean(op.get("description") or "")
            first = re.split(r"(?<=[.!?])\s+", desc)[0] if desc else ""
            text = first if len(first) > len(summary) else summary
            entry = {
                "id": slug_id("scrappa", path),
                "platform": platform,
                "method": method,
                "path": path,
                "summary": (text or summary or path)[:300],
            }
            title = short_name(summary, entry["summary"])
            if title:
                entry["name"] = title
            if platform == "linkedin":
                # Profiles, people search and posts (authors, commenters) are a real person's data;
                # ad library and job routes describe companies and their listings.
                entry["people_data"] = not re.search(r"/(ads|jobs?)(-|/|$)", path.split("linkedin", 1)[-1])
            credits = op.get("x-credits") or {}
            high, low = credits.get("max"), credits.get("min")
            if high in (None, 0):
                entry["price"], entry["provenance"] = {"value": "0", "currency": "USD", "unit": "call"}, None
                entry["settle"] = None  # free: never settles from the provider-wide reported charge
            else:
                entry["price"] = {"value": str(high), "currency": "credit", "per": 1, "unit": "call"}
                if low != high:
                    entry["price"]["note"] = clean(credits.get("rule") or "")
            inp = _scrappa_params(op)
            if inp:
                entry["input"] = inp
            one_of = op.get("x-required-one-of")
            if one_of:
                entry["note"] = "Send one of: " + "; ".join(" + ".join(group) for group in one_of) + "."
            endpoints.append(entry)

    source = {
        "method": "openapi x-credits",
        "ingested": str(date.today()),
        "spec_urls": [SCRAPPA_SPEC],
    }
    notes = [
        "",
        "Scrappa publishes one OpenAPI document; every operation carries x-credits {min, max, rule}.",
        "The price is the operation's maximum credits; a call settles on the X-Credits-Charged header",
        "(the core file's defaults), so a range such as 1 to 50 pages bills only what was fetched.",
        "`platform` is the shared-taxonomy platform the data is about; Google surfaces fold into `google`.",
        f"Left out: {excluded['own account']} own-account route(s) (account, auth, zapier), "
        f"{excluded['request body']} POST route(s) that need a request body, and "
        f"{excluded['no taxonomy platform']} route(s) in {len(unmapped)} source(s) with no platform in capabilities.yaml.",
        "No row carries a test_request: bulk verification is catalog_verify_extended.py's job.",
    ]
    return write_extended("scrappa", source, endpoints, notes, carry_input=False), {"excluded": excluded, "unmapped": unmapped}


INGESTERS = {
    "anyapi": ingest_anyapi,
    "tikhub": ingest_tikhub,
    "dataforseo": ingest_dataforseo,
    "justoneapi": ingest_justoneapi,
    "openrouter": ingest_openrouter,
    "replicate": ingest_replicate,
    "scrappa": ingest_scrappa,
}


# FIRST-PARTY OAUTH PROVIDERS
#
# The scraper providers above sell breadth, and their extended tier reads as a menu. These nine
# are the opposite: one connected account, and the question the founder asked is "what can this
# credential actually DO?". Three things are therefore different here and are worth stating once:
#
#   - **Scope gaps are data, not a filter.** A method whose Google/X scopes are NOT covered by what
#     treg's OAuth apps request is still listed, and the run prints each missing scope.
#     Dropping them would hide exactly the list someone needs in order to decide which scopes to
#     add to the registered apps. Nothing generated here is callable-by-default in the way a
#     scraper route is, so "listed" never implies "works today".
#   - **Some methods live on a SIBLING HOST.** Google splits one product across several
#     `*.googleapis.com` services (GA4 reporting vs GA4 admin; four separate My Business services)
#     while `OAuthProvider.base_url` names exactly one. Those entries carry `host:` and their
#     `path` is relative to THAT host, not to base_url (the `host:` rule in
#     docs/context/architecture/catalog.md), recorded explicitly instead of silently producing
#     paths that 404 against the provisioned tool.
#   - **No test_request, no verification.** These call a real business's own account; a generated
#     test request would need a property id, a customer id or a Page id that no spec can supply.
#     A later wave replays them through `--via-treg` with a live connection.
#
# Core-wins dedup compares paths with their placeholders NORMALISED ({property} == {property_id}),
# because a hand-curated core file and a machine spec never agree on placeholder spelling — the
# naive (method, path) comparison is what let every DataForSEO core route reappear in extended.


def _route_key(method: str, path: str) -> tuple[str, str]:
    return str(method).upper(), re.sub(r"\{[^}]*\}", "{}", str(path))


def core_route_keys(provider: str) -> set[tuple[str, str]]:
    return {_route_key(m, p) for m, p in core_routes(provider)}


def _oauth_source(method: str, urls: list[str]) -> dict:
    return {"method": method, "ingested": str(date.today()), "spec_urls": urls}


# Every Google REST API publishes a machine-readable Discovery document describing every method:
# httpMethod, flatPath (the URL relative to the service host), a description, the full parameter
# list with types/required flags/enums, and the OAuth scopes the method accepts.

_DISCOVERY = "https://{svc}.googleapis.com/$discovery/rest?version={ver}"


def google_discovery(service: str, version: str, refresh: bool) -> dict:
    return json.loads(fetch(
        _DISCOVERY.format(svc=service, ver=version),
        f"google_discovery_{service}_{version}.json", refresh=refresh, headers=_JSON_HDR,
    ))


def google_methods(doc: dict) -> list[dict]:
    """Every method in a discovery document, flattened out of its nested resource tree."""
    out: list[dict] = []

    def walk(res: dict) -> None:
        for _, r in sorted((res.get("resources") or {}).items()):
            for _, m in sorted((r.get("methods") or {}).items()):
                out.append(m)
            walk(r)

    walk(doc)
    return out


def _google_input(m: dict) -> dict:
    """`input` from the discovery method's parameter block — names, types, required, enums."""
    inp: dict = {}
    path_p: dict = {}
    query_p: dict = {}
    for name, p in sorted((m.get("parameters") or {}).items()):
        entry: dict = {"type": p.get("type", "string"), "required": bool(p.get("required"))}
        note = clean(p.get("description") or "")
        if note:
            entry["note"] = note[:300]
        if p.get("enum"):
            entry["enum"] = p["enum"]
        (path_p if p.get("location") == "path" else query_p)[name] = entry
    if path_p:
        inp["pathParams"] = path_p
    if query_p:
        inp["queryParams"] = query_p
    if m.get("request"):
        ref = str((m["request"] or {}).get("$ref") or "object")
        inp["bodyType"] = "json"
        inp["body"] = {
            "type": "object", "required": True,
            "note": f"JSON body — the {ref} resource; see the method's API reference for its fields",
        }
    return inp


def _scope_gap(needed: list[str], granted: set[str]) -> str:
    """Empty when this credential can call the method; otherwise what is missing, in one line.

    Google's discovery lists ALTERNATIVE scopes (holding any one of them suffices), so the test is
    an intersection, not a subset.
    """
    if not needed or set(needed) & granted:
        return ""
    short = [s.rsplit("/", 1)[-1] for s in needed]
    return ("treg's OAuth app does not request this; needs one of: " + ", ".join(sorted(short)))


def google_entry(
    provider: str, m: dict, *, platform: str, granted: set[str],
    host: str = "", scope: str = "own_account", price: dict | None = None, docs_url: str = "",
) -> dict:
    """One extended entry from one discovery method.

    `path` prefers the media-upload URL when the method has one — an upload goes to
    /upload/<service>/… and posting the metadata URL instead is a silent 400.
    """
    upload = (((m.get("mediaUpload") or {}).get("protocols") or {}).get("simple") or {}).get("path")
    path = upload or ("/" + str(m.get("flatPath") or m.get("path") or "").lstrip("/"))
    mid = str(m["id"])
    desc = clean(m.get("description") or "")
    tail = ".".join(mid.split(".")[-2:])
    entry: dict = {
        "id": slug_id(provider, mid),
        "platform": platform,
        "method": str(m["httpMethod"]).upper(),
        "path": path,
        "summary": (f"{tail} — {desc}" if desc else tail)[:400],
        "scope": scope,
    }
    if host:
        entry["host"] = host
    if price:
        entry["price"] = price
    if docs_url:
        entry["docs_url"] = docs_url
    gap = _scope_gap(m.get("scopes") or [], granted)
    if gap:
        entry["scope_gap"] = gap
    inp = _google_input(m)
    if inp:
        entry["input"] = inp
    return entry


def google_flat_path_params(entry: dict) -> dict:
    """Align Discovery parameters with the atomic placeholders in Google's ``flatPath``.

    Discovery describes hierarchical routes semantically as one ``parent``/``path``/``name``
    resource, while ``flatPath`` expands that resource into placeholders such as ``accountsId`` and
    ``containersId``. treg intentionally percent-encodes each catalog placeholder as one path
    segment, so advertising the semantic resource name would both generate an unusable command and
    encode its hierarchy as ``%2F``. Keep the flattened route and expose its atomic ids instead.

    This helper is initially applied only to GTM. Analytics and Business Profile have older
    generated metadata with the same mismatch; repairing and regenerating those catalogs belongs in
    a separate change rather than silently broadening the GTM provider diff.
    """
    names = list(dict.fromkeys(re.findall(r"{([A-Za-z0-9_]+)}", str(entry.get("path") or ""))))
    if not names:
        return entry
    inp = entry.get("input")
    if not isinstance(inp, dict):
        inp = {}
        entry["input"] = inp
    current = inp.get("pathParams")
    if isinstance(current, dict) and set(current) == set(names):
        return entry
    inp["pathParams"] = {
        name: {
            "type": "string",
            "required": True,
            "note": (
                f"Atomic {name} path segment from Google's expanded resource name; "
                "do not pass a slash-delimited parent/path value"
            ),
        }
        for name in names
    }
    return entry


FREE_QUOTA = {"value": "0", "currency": "USD", "unit": "call",
              "note": "no per-call charge; billed against the API's daily quota"}


def ingest_google_search_console(refresh: bool) -> tuple[Path, dict]:
    provider = "google-search-console"
    doc = google_discovery("searchconsole", "v1", refresh)
    granted = {
        "https://www.googleapis.com/auth/webmasters",
        "https://www.googleapis.com/auth/webmasters.readonly",
    }
    skip = core_route_keys(provider)
    endpoints, gaps = [], 0
    for m in google_methods(doc):
        # the Mobile-Friendly Test declares no scope at all: it tests any public URL and merely
        # happens to be hosted here, so it is not an own-account read
        public = not (m.get("scopes") or [])
        e = google_entry(provider, m, platform="search-console", granted=granted, price=FREE_QUOTA,
                         scope="any_account" if public else "own_account",
                         docs_url="https://developers.google.com/webmaster-tools/v1/api_reference_index")
        if _route_key(e["method"], e["path"]) in skip:
            continue
        gaps += bool(e.get("scope_gap"))
        endpoints.append(e)
    notes = [
        "",
        "Source: the searchconsole v1 Discovery document, which covers BOTH surfaces of the product —",
        "the legacy `webmasters/v3/…` resources (sites, sitemaps, searchanalytics) and the newer",
        "`v1/…` ones (URL Inspection, the Mobile-Friendly Test). Both are served by",
        "searchconsole.googleapis.com, so every path here is relative to the provider's base_url.",
        "",
        "treg requests webmasters.readonly by default and webmasters for the `write` capability, so",
        "every method is reachable — sites.add/delete and sitemaps.submit/delete need `write`.",
        "urlTestingTools.mobileFriendlyTest.run declares NO scope: it is a public tool that happens to",
        "live on this host, so it is marked scope any_account.",
    ]
    return write_extended(provider, _oauth_source(
        "google discovery document",
        ["https://searchconsole.googleapis.com/$discovery/rest?version=v1"],
    ), endpoints, notes), {"scope_gaps": gaps}


def ingest_google_analytics(refresh: bool) -> tuple[Path, dict]:
    provider = "google-analytics"
    granted = {"https://www.googleapis.com/auth/analytics.readonly"}
    skip = core_route_keys(provider)
    endpoints, gaps, admin = [], 0, 0
    for m in google_methods(google_discovery("analyticsdata", "v1beta", refresh)):
        e = google_entry(provider, m, platform="google-analytics", granted=granted, price=FREE_QUOTA,
                         docs_url="https://developers.google.com/analytics/devguides/reporting/data/v1")
        if _route_key(e["method"], e["path"]) in skip:
            continue
        gaps += bool(e.get("scope_gap"))
        endpoints.append(e)
    for m in google_methods(google_discovery("analyticsadmin", "v1beta", refresh)):
        e = google_entry(provider, m, platform="google-analytics", granted=granted, price=FREE_QUOTA,
                         host="analyticsadmin.googleapis.com",
                         docs_url="https://developers.google.com/analytics/devguides/config/admin/v1")
        if _route_key(e["method"], e["path"]) in skip:
            continue
        gaps += bool(e.get("scope_gap"))
        admin += 1
        endpoints.append(e)
    notes = [
        "",
        "TWO HOSTS. Google splits GA4 in half: reporting (runReport, runRealtimeReport, funnels,",
        "pivots) is analyticsdata.googleapis.com — the provider's base_url — while everything that",
        "DESCRIBES the account (properties, data streams, custom dimensions, audiences, links to",
        "Ads/BigQuery/Search Console) is analyticsadmin.googleapis.com.",
        "",
        f"The {admin} Admin API entries below carry `host: analyticsadmin.googleapis.com` and their",
        "`path` is relative to THAT host. They are listed rather than dropped because the same OAuth",
        "token calls both and they are most of what a connected GA4 account can do — but the tool",
        "treg auto-provisions is bound to analyticsdata, so calling one needs a second tool bound to",
        "the admin host (or `treg connections resources`, which already does the property listing).",
        "Every entry WITHOUT a `host:` is callable through the provisioned google-analytics tool.",
        "",
        "treg requests analytics.readonly only. Every Admin write method (create/update/delete/",
        "archive) needs analytics.edit, which the ingest prints as a scope gap — the answer to",
        "'which scope would make GA4 writable'.",
    ]
    return write_extended(provider, _oauth_source(
        "google discovery documents (analyticsdata + analyticsadmin)",
        ["https://analyticsdata.googleapis.com/$discovery/rest?version=v1beta",
         "https://analyticsadmin.googleapis.com/$discovery/rest?version=v1beta"],
    ), endpoints, notes), {"scope_gaps": gaps, "admin": admin}


def ingest_google_tag_manager(refresh: bool) -> tuple[Path, dict]:
    provider = "google-tag-manager"
    granted = {
        "https://www.googleapis.com/auth/tagmanager.readonly",
        "https://www.googleapis.com/auth/tagmanager.edit.containers",
        "https://www.googleapis.com/auth/tagmanager.edit.containerversions",
        "https://www.googleapis.com/auth/tagmanager.publish",
    }
    skip = core_route_keys(provider)
    endpoints, gaps = [], 0
    for m in google_methods(google_discovery("tagmanager", "v2", refresh)):
        e = google_entry(
            provider,
            m,
            platform="google-tag-manager",
            granted=granted,
            price=FREE_QUOTA,
            docs_url="https://developers.google.com/tag-platform/tag-manager/api/reference/rest/v2",
        )
        google_flat_path_params(e)
        if _route_key(e["method"], e["path"]) in skip:
            continue
        gaps += bool(e.get("scope_gap"))
        endpoints.append(e)
    notes = [
        "",
        "ONE HOST. Every path is relative to https://tagmanager.googleapis.com, the OAuth",
        "provider's base_url. treg's cumulative read/write/manage capabilities grant readonly,",
        "edit.containers, edit.containerversions, and publish respectively.",
        "",
        "Methods that require tagmanager.delete.containers, tagmanager.manage.users, or",
        "tagmanager.manage.accounts remain listed for discoverability, but are",
        "intentionally unavailable: treg does not request destructive container deletion or account",
        "administration access.",
    ]
    return write_extended(provider, _oauth_source(
        "google discovery document",
        ["https://tagmanager.googleapis.com/$discovery/rest?version=v2"],
    ), endpoints, notes), {"scope_gaps": gaps}


# Google retired the single "My Business API v4" into SIX narrow services, each on its own host.
# base_url is the account-management one, so only that family is callable through the provisioned
# tool; the rest carry `host:`. Reviews never made the migration and still live on the legacy v4
# host, which publishes NO discovery document — those few routes are hand-listed and flagged.

GBP_SERVICES = [
    ("mybusinessaccountmanagement", "v1", ""),  # == base_url: no host override needed
    ("mybusinessbusinessinformation", "v1", "mybusinessbusinessinformation.googleapis.com"),
    ("businessprofileperformance", "v1", "businessprofileperformance.googleapis.com"),
    ("mybusinessqanda", "v1", "mybusinessqanda.googleapis.com"),
    ("mybusinessplaceactions", "v1", "mybusinessplaceactions.googleapis.com"),
    ("mybusinessnotifications", "v1", "mybusinessnotifications.googleapis.com"),
    ("mybusinessverifications", "v1", "mybusinessverifications.googleapis.com"),
]

# The legacy v4 surface, which has no discovery document (https://mybusiness.googleapis.com/
# $discovery/rest?version=v4 answers 404). Reviews are the reason anyone connects this provider,
# so the handful that matter are transcribed from the published v4 reference. Kept deliberately
# short — hand-transcribed paths are how typos ship (catalog.md, step 1).
GBP_V4 = [
    ("reviews-get", "GET", "/v4/accounts/{account_id}/locations/{location_id}/reviews/{review_id}",
     "reviews.get — Read a single review left on one of your listings"),
    ("reviews-deletereply", "DELETE",
     "/v4/accounts/{account_id}/locations/{location_id}/reviews/{review_id}/reply",
     "reviews.deleteReply — Delete the business's public reply to a review"),
    ("reviews-batchget", "GET", "/v4/accounts/{account_id}/locations:batchGetReviews",
     "reviews.batchGetReviews — Read reviews across several of your listings in one call"),
    ("media-list", "GET", "/v4/accounts/{account_id}/locations/{location_id}/media",
     "media.list — List the photos and videos on one of your listings"),
    ("media-create", "POST", "/v4/accounts/{account_id}/locations/{location_id}/media",
     "media.create — Add a photo or video to one of your listings"),
    ("localposts-list", "GET", "/v4/accounts/{account_id}/locations/{location_id}/localPosts",
     "localPosts.list — List the local posts (offers, updates, events) on one of your listings"),
    ("localposts-create", "POST", "/v4/accounts/{account_id}/locations/{location_id}/localPosts",
     "localPosts.create — Publish a local post (offer, update or event) to one of your listings"),
]


def ingest_google_business_profile(refresh: bool) -> tuple[Path, dict]:
    provider = "google-business-profile"
    granted = {"https://www.googleapis.com/auth/business.manage"}
    skip = core_route_keys(provider)
    endpoints, off_host = [], 0
    for service, version, host in GBP_SERVICES:
        for m in google_methods(google_discovery(service, version, refresh)):
            e = google_entry(provider, m, platform="google-business", granted=granted,
                             host=host, price=FREE_QUOTA,
                             docs_url=f"https://developers.google.com/my-business/reference/{service}/rest")
            if _route_key(e["method"], e["path"]) in skip:
                continue
            # discovery ids collide across the six services (accounts.list exists in three of them)
            e["id"] = slug_id(provider, f"{service.removeprefix('mybusiness')}-{m['id']}")
            off_host += bool(host)
            endpoints.append(e)
    for slug, method, path, summary in GBP_V4:
        if _route_key(method, path) in skip:
            continue
        endpoints.append({
            "id": f"{provider}.v4-{slug}", "platform": "google-business",
            "method": method, "path": path, "summary": summary, "scope": "own_account",
            "host": "mybusiness.googleapis.com", "price": FREE_QUOTA,
            "docs_url": "https://developers.google.com/my-business/reference/rest/v4/accounts.locations.reviews",
        })
    notes = [
        "",
        "SIX HOSTS, plus a legacy one. Google broke the old My Business API into narrow services, one",
        "host each. base_url is mybusinessaccountmanagement.googleapis.com, so only that family is",
        "callable through the provisioned tool; every other entry carries `host:` and its `path` is",
        "relative to THAT host. Services covered: accountmanagement (accounts, admins, invitations),",
        "businessinformation (locations, attributes, categories, chains), businessprofileperformance",
        "(daily metrics and search keywords), qanda (questions and answers), placeactions, ",
        "notifications, verifications.",
        "",
        "Reviews never migrated: they are still on mybusiness.googleapis.com/v4, which publishes NO",
        "discovery document. The 7 v4 entries here are hand-transcribed from the published reference",
        "and are the only ones in this file not machine-derived — treat their paths with more",
        "suspicion than the rest. (The core file's two review endpoints have the same origin.)",
        "",
        "No scope gap is computed: the My Business discovery documents declare no scopes at all, so",
        "coverage cannot be computed from the spec. business.manage — what treg requests — is in",
        "practice the single scope the whole family uses. The real gate on this provider is not the",
        "scope but Google's separate Business Profile API quota grant, which starts every project at",
        "zero requests per day.",
    ]
    return write_extended(provider, _oauth_source(
        "google discovery documents (six My Business services) + hand-listed legacy v4 reviews",
        [_DISCOVERY.format(svc=s, ver=v) for s, v, _ in GBP_SERVICES]
        + ["https://developers.google.com/my-business/reference/rest/v4/accounts.locations.reviews"],
    ), endpoints, notes), {"off_host": off_host}


# Quota, not money, is what runs out on the YouTube Data API: a project gets 10,000 units a day and
# a single search.list costs 100 of them. The per-method costs below are the published quota table
# (developers.google.com/youtube/v3/determine_quota_cost) — the discovery document does not carry
# them, and an agent that does not know search.list is 100x a videos.list will exhaust a day's
# quota in 100 calls.
YT_QUOTA = {
    "youtube.search.list": 100,
    "youtube.captions.list": 50, "youtube.captions.insert": 400, "youtube.captions.update": 450,
    "youtube.captions.download": 200, "youtube.captions.delete": 50,
    "youtube.videos.insert": 1600, "youtube.videos.getRating": 1,
}
# Reads that return the same data for anybody — the connected account is just how we authenticate.
YT_PUBLIC = {
    "youtube.videos.list", "youtube.search.list", "youtube.channels.list",
    "youtube.commentThreads.list", "youtube.comments.list", "youtube.playlists.list",
    "youtube.playlistItems.list", "youtube.channelSections.list", "youtube.activities.list",
    "youtube.videoCategories.list", "youtube.guideCategories.list", "youtube.i18nLanguages.list",
    "youtube.i18nRegions.list", "youtube.playlistImages.list", "youtube.members.list",
}


def _yt_quota(mid: str) -> int:
    if mid in YT_QUOTA:
        return YT_QUOTA[mid]
    return 1 if mid.endswith(".list") else 50


def ingest_youtube(refresh: bool) -> tuple[Path, dict]:
    provider = "youtube"
    doc = google_discovery("youtube", "v3", refresh)
    granted = {
        "https://www.googleapis.com/auth/youtube.readonly",
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube",
        "https://www.googleapis.com/auth/youtube.force-ssl",
    }
    skip = core_route_keys(provider)
    endpoints, gaps, units = [], 0, 0
    for m in google_methods(doc):
        mid = str(m["id"])
        q = _yt_quota(mid)
        cost = {"type": "free", "value": 0.0, "currency": "USD",
                "note": f"{q} quota unit{'s' if q != 1 else ''} per call "
                        f"(default project allowance: 10,000 units/day)"}
        e = google_entry(provider, m, platform="youtube", granted=granted, cost=cost,
                         scope="any_account" if mid in YT_PUBLIC else "own_account",
                         docs_url="https://developers.google.com/youtube/v3/docs")
        if _route_key(e["method"], e["path"]) in skip:
            continue
        gaps += bool(e.get("scope_gap"))
        units += q
        endpoints.append(e)
    notes = [
        "",
        "Source: the youtube v3 Discovery document — the complete Data API. Paths are relative to",
        "base_url (youtube.googleapis.com); the three upload methods correctly point at the",
        "/upload/… URL rather than the metadata one, which is a 400 if you post a body to it.",
        "",
        "COST IS QUOTA, NOT MONEY. Nothing here is billed, but a project gets 10,000 units a day and",
        "the methods are not equal: a list is 1 unit, a write is 50, search.list is 100, captions",
        "cost 200-450 and a video UPLOAD is 1600 — six uploads is more than half a day's allowance.",
        "Each entry's cost.note carries its published unit price (from YouTube's quota-cost table;",
        "the discovery document does not include it).",
        "",
        "scope: `any_account` marks the reads that return the same public data for anyone (videos,",
        "search, channels, comments, playlists) — the connection is just how the call authenticates.",
        "Everything else acts on the connected channel.",
        "",
        "Only 2 scope gaps, both channel memberships (members.list, membershipsLevels.list), which",
        "need youtube.channel-memberships.creator. The `manage` capability's four scopes cover the",
        "entire rest of the Data API — including the content-owner methods, which accept plain",
        "`youtube` as an alternative to youtubepartner and so are NOT gaps, though they are only",
        "meaningful to a CMS partner account.",
    ]
    return write_extended(provider, _oauth_source(
        "google discovery document",
        ["https://youtube.googleapis.com/$discovery/rest?version=v3",
         "https://developers.google.com/youtube/v3/determine_quota_cost"],
    ), endpoints, notes), {"scope_gaps": gaps, "quota_units": units}


# The Google Ads API has no discovery document or OpenAPI spec worth ingesting: apart from a
# handful of mutate services, ONE endpoint (googleAds:searchStream) answers everything, and what
# varies is the GAQL `FROM` clause. So the unit of coverage here is the RESOURCE, not the route —
# forty entries pointing at the same path, each documenting one thing you can query. That is what
# an agent actually needs: it already knows how to POST a query, it does not know that
# `search_term_view` is where the actual user searches live.
GADS_VERSION = "v25"  # must track OAuthProvider.examples / core google-ads.yaml
GADS_RESOURCES: list[tuple[str, str]] = [
    ("campaign", "Campaigns — name, status, budget, bidding strategy, start/end dates and all campaign-level metrics"),
    ("ad_group", "Ad groups — name, status, type, CPC bid and ad-group-level metrics"),
    ("ad_group_ad", "The individual ads — headlines, descriptions, final URLs, approval status and per-ad metrics"),
    ("ad_group_criterion", "Everything targeted or excluded in an ad group: keywords, audiences, placements, with bids"),
    ("keyword_view", "Per-keyword performance — the metrics view over ad_group_criterion keywords"),
    ("search_term_view", "The actual queries people typed that triggered your ads, and what each cost"),
    ("campaign_budget", "Budgets — daily amount, delivery method, and which campaigns share them"),
    ("campaign_criterion", "Campaign-level targeting and exclusions: locations, languages, devices, negative keywords"),
    ("customer", "The account itself — name, currency, timezone, auto-tagging, and account-level metrics"),
    ("customer_client", "Every account under a manager (MCC), including the hierarchy level and whether it is a manager"),
    ("conversion_action", "Conversion actions — what counts as a conversion, its category, value and counting rules"),
    ("change_event", "Who changed what in the account in the last 30 days, old value and new value"),
    ("change_status", "Which resources changed since a timestamp — the cheap way to poll for edits"),
    ("bidding_strategy", "Portfolio bidding strategies and their targets (target CPA, target ROAS, maximise conversions)"),
    ("billing_setup", "Billing setups and payment accounts attached to the customer"),
    ("account_budget", "Account-level budgets and their approved spending limits (invoiced accounts)"),
    ("asset", "Assets — images, videos, text, sitelinks, callouts — and where each is used"),
    ("asset_group", "Asset groups (Performance Max) with their status and per-group metrics"),
    ("campaign_asset", "Which assets are attached to which campaign, and in what field type"),
    ("customer_asset", "Assets attached at the account level"),
    ("ad_group_ad_asset_view", "Per-asset performance inside a specific ad — which headline actually pulled"),
    ("audience", "Audiences defined in the account and their segments"),
    ("user_list", "Remarketing and customer-match lists, their size and eligibility per network"),
    ("user_interest", "The affinity and in-market interest taxonomy available for targeting"),
    ("campaign_audience_view", "Audience performance at campaign level"),
    ("ad_group_audience_view", "Audience performance at ad-group level"),
    ("age_range_view", "Performance split by the viewer's age bracket"),
    ("gender_view", "Performance split by the viewer's gender"),
    ("parental_status_view", "Performance split by parental status"),
    ("income_range_view", "Performance split by household income bracket"),
    ("geographic_view", "Performance by the location that triggered the ad (physical or interest)"),
    ("user_location_view", "Performance by where the user actually was, ignoring location-of-interest"),
    ("location_view", "Performance per targeted location criterion"),
    ("ad_schedule_view", "Performance by day of week and hour of day"),
    ("detail_placement_view", "Exact URLs and apps your Display/Video ads ran on"),
    ("managed_placement_view", "Performance of placements you chose yourself"),
    ("topic_view", "Performance of Display topic targeting"),
    ("landing_page_view", "Performance grouped by the unexpanded final URL"),
    ("shopping_performance_view", "Shopping metrics broken down by product attributes (brand, category, item id)"),
    ("recommendation", "Google's own optimisation suggestions for the account, with their estimated impact"),
    ("paid_organic_search_term_view", "Paid and organic side by side per query — needs Search Console linked"),
    ("click_view", "Individual clicks with GCLID and location, for the last 90 days"),
]


def ingest_google_ads(refresh: bool) -> tuple[Path, dict]:
    provider = "google-ads"
    skip = core_route_keys(provider)
    path = f"/{GADS_VERSION}/customers/{{customer_id}}/googleAds:searchStream"
    endpoints = []
    for resource, summary in GADS_RESOURCES:
        if _route_key("POST", path) in skip:
            break
        endpoints.append({
            "id": f"{provider}.gaql-{resource.replace('_', '-')}",
            "platform": "google-ads",
            "method": "POST",
            "path": path,
            "summary": f"GAQL FROM {resource} — {summary}",
            "scope": "own_account",
            "price": {"value": "0", "currency": "USD", "unit": "call",
                      "note": "no per-call charge; counts against the developer token's daily "
                              "operation limit (Basic access: 15,000 operations/day)"},
            "input": {
                "pathParams": {"customer_id": {
                    "type": "string", "required": True,
                    "note": "the 10-digit Google Ads customer id, no dashes; from listAccessibleCustomers"}},
                "bodyType": "json",
                "body": {"type": "object", "required": True,
                         "note": f'{{"query": "SELECT <fields> FROM {resource} '
                                 f'WHERE segments.date DURING LAST_30_DAYS"}}'},
                "note": f"Resource: {resource}. Its selectable fields, segments and metrics are listed at "
                        f"https://developers.google.com/google-ads/api/fields/{GADS_VERSION}/{resource}. "
                        f"searchStream returns the whole result set in one streamed response and takes no "
                        f"page size; googleAds:search is the paginated twin (curated in the core file).",
            },
            "docs_url": f"https://developers.google.com/google-ads/api/fields/{GADS_VERSION}/{resource}",
        })
    notes = [
        "",
        "NOT A ROUTE LIST — A RESOURCE LIST. The Google Ads API publishes no discovery document or",
        "OpenAPI spec, and it would not help if it did: one endpoint, googleAds:searchStream, answers",
        "every read, and what actually varies is the GAQL `FROM` clause. So each entry below is one",
        f"QUERYABLE RESOURCE pointed at that single path, capped at the {len(GADS_RESOURCES)} an agent would realistically",
        "reach for out of ~180 the API defines. `input.note` names the resource and links its field",
        "reference; `docs_url` goes straight to the selectable fields, segments and metrics.",
        "",
        f"API version {GADS_VERSION}, matching the core file and OAuthProvider.examples. A wrong version 404s as",
        "HTML rather than JSON, so this must be bumped in all three places together.",
        "",
        "Every call needs BOTH the OAuth bearer and a developer-token header from an approved manager",
        "(MCC) account — see OAuthProvider.extra_credential_note. The adwords scope treg requests",
        "covers the whole API, so there are no scope gaps here; the gate is the developer token's",
        "access level (Basic caps the account at 15,000 operations/day).",
    ]
    return write_extended(provider, _oauth_source(
        "official GAQL resource reference (one entry per queryable resource)",
        [f"https://developers.google.com/google-ads/api/fields/{GADS_VERSION}/overview",
         f"https://developers.google.com/google-ads/api/reference/rpc/{GADS_VERSION}/overview"],
    ), endpoints, notes), {}


X_OPENAPI = "https://api.twitter.com/2/openapi.json"
# All scopes available across the X consent options. Anything else is a scope gap.
X_GRANTED = {"tweet.read", "tweet.write", "media.write", "bookmark.read", "bookmark.write", "users.read",
             "offline.access", "dm.read", "dm.write"}
# Path fragments that make a route act on the CONNECTED account rather than read public data.
X_OWN = re.compile(
    r"/(me|dm_conversations|dm_events|bookmarks|blocking|muting|compliance|usage"
    r"|account_activity|webhooks|reverse_chronological)\b")


# X PRICING IS PAY-PER-USE AND THE BILL LANDS ON TREG's APP, so an extended entry that says "free"
# is not a cosmetic slip — it is a price we published and then charged against.
#
# X publishes a RATE CARD PER RESOURCE TYPE, not one read price and one write price
# (docs.x.com/x-api/getting-started/pricing). Flattening it is how "create a list" ends up billed at
# the post-creation rate — 50% over the real $0.010. The card is transcribed below verbatim so the
# mapping can be audited against it line by line, and every route names the row it was priced from.
#
# OWNED READS ($0.001/resource) DO NOT APPLY TO US. The discount needs the authenticated user to be
# "the owner of the developer app" — on a registry connect the app is treg's and the user is a
# stranger to it, so a connected member reading their own timeline pays the ordinary Posts rate.
# Pricing those routes at $0.001 would have under-billed the calls treg is charged the most for.
X_PRICING_URL = "https://docs.x.com/x-api/getting-started/pricing"
X_PRICE_CHECKED = "2026-12-22"

# (value, cost type, unit) exactly as the card states it. Reads are per RESOURCE RETURNED; the
# entries marked per_call are the card's own per-REQUEST rows (counts and trends sit in the write
# table despite being GETs).
X_RATES = {
    "posts":       (0.005, "per_result", "post"),     # Posts: Read
    "user":        (0.010, "per_result", "user"),     # User: Read / Following-Followers: Read
    "dm_event":    (0.010, "per_result", "result"),   # DM Event: Read
    "list":        (0.005, "per_result", "result"),   # List: Read
    "space":       (0.005, "per_result", "result"),   # Space: Read
    "community":   (0.005, "per_result", "result"),   # Community: Read
    "note":        (0.005, "per_result", "result"),   # Note: Read
    "like":        (0.001, "per_result", "result"),   # Like: Read
    "mute":        (0.001, "per_result", "result"),   # Mute: Read
    "block":       (0.001, "per_result", "result"),   # Block: Read
    "counts_recent": (0.005, "per_call", "call"),     # Counts: Recent
    "counts_all":  (0.010, "per_call", "call"),       # Counts: All
    "trends":      (0.010, "per_call", "call"),       # Trends
    "post_create": (0.015, "per_call", "call"),       # Post: Create ($0.200 with a URL)
    "dm_create":   (0.015, "per_call", "call"),       # DM Interaction: Create
    "interaction": (0.015, "per_call", "call"),       # User Interaction: Create
    "int_delete":  (0.010, "per_call", "call"),       # Interaction: Delete
    "content":     (0.005, "per_call", "call"),       # Content: Manage
    "list_create": (0.010, "per_call", "call"),       # List: Create
    "list_manage": (0.005, "per_call", "call"),       # List: Manage
    "bookmark":    (0.005, "per_call", "call"),       # Bookmark
    "media_meta":  (0.005, "per_call", "call"),       # Media Metadata
    "privacy":     (0.010, "per_call", "call"),       # Privacy: Update
    "mute_delete": (0.005, "per_call", "call"),       # Mute: Delete
}
# The rate a route earns when the card names no row for its resource (webhooks, subscriptions,
# connections, stream rules, media upload, compliance jobs, analytics). It is the figure
# `api._oauth_billed_estimate` falls back to, so the published price still equals the metered one —
# `inferred` says we are quoting treg's fallback, not a rate X published.
X_FALLBACK_READ, X_FALLBACK_WRITE = "posts", "post_create"

# Page sizes X documents in prose and leaves out of the spec.
X_PAGE_DEFAULTS = {"/2/users/{id}/mentions": 10}

# (methods, path regex, rate key, confidence). FIRST MATCH WINS, so the specific rows precede the
# families they sit inside. `documented` means the card names this resource; `inferred` means the
# route's resource type is a judgement call (a route returning the users who liked a post could be
# read as User: Read or Like: Read — it takes the dearer reading, since treg pays the difference).
X_ROUTE_RATES: list[tuple[str, str, str, str]] = [
    # Writes: the specific actions first.
    ("POST",            r"^/2/lists$",                              "list_create", "documented"),
    ("PUT|DELETE",      r"^/2/lists/\{[^}]+\}$",                    "list_manage", "documented"),
    ("POST|DELETE",     r"^/2/lists/\{[^}]+\}/members",             "list_manage", "documented"),
    ("POST|DELETE",     r"/(followed_lists|pinned_lists)(/|$)",     "list_manage", "documented"),
    ("POST|DELETE",     r"/bookmarks(/|$)",                         "bookmark",    "documented"),
    ("POST|DELETE",     r"^/2/media/(metadata|subtitles)$",          "media_meta",  "documented"),
    ("DELETE",          r"/muting/",                                "mute_delete", "documented"),
    ("DELETE",          r"/(likes|retweets|following)/",            "int_delete",  "documented"),
    ("POST",            r"/(likes|retweets|following|muting)$",     "interaction", "documented"),
    ("POST",            r"^/2/users/\{[^}]+\}/dm/(un)?block$",       "privacy",     "inferred"),
    ("POST",            r"^/2/dm_conversations(/|$)|^/2/chat/conversations/\{[^}]+\}/messages",
                                                                    "dm_create",   "documented"),
    ("POST",            r"^/2/chat/conversations",                  "dm_create",   "inferred"),
    ("DELETE",          r"^/2/dm_events/",                          "int_delete",  "inferred"),
    ("DELETE",          r"^/2/tweets/\{[^}]+\}$",                   "int_delete",  "inferred"),
    ("PUT",             r"^/2/tweets/\{[^}]+\}/hidden$",            "content",     "documented"),
    ("POST|DELETE",     r"^/2/(notes|articles|broadcasts)",          "content",     "inferred"),
    # Reads: per-resource rows.
    ("GET",             r"^/2/tweets/counts/recent$",               "counts_recent", "documented"),
    ("GET",             r"^/2/tweets/counts/all$",                  "counts_all",  "documented"),
    ("GET",             r"^/2/trends/",                             "trends",      "documented"),
    ("GET",             r"^/2/users/personalized_trends$",          "trends",      "inferred"),
    ("GET",             r"^/2/likes/",                              "like",        "documented"),
    ("GET",             r"/muting$",                                "mute",        "documented"),
    ("GET",             r"/blocking$",                              "block",       "documented"),
    ("GET",             r"^/2/(dm_events|dm_conversations)|^/2/chat/conversations/\{[^}]+\}/events$",
                                                                    "dm_event",    "documented"),
    ("GET",             r"^/2/communities/",                        "community",   "documented"),
    ("GET",             r"^/2/spaces(/|$)(?!.*\{[^}]+\}/(tweets|buyers))", "space", "documented"),
    ("GET",             r"^/2/notes/search/",                       "note",        "documented"),
    ("GET",             r"^/2/lists/\{[^}]+\}$",                    "list",        "documented"),
    ("GET",             r"/(owned_lists|followed_lists|list_memberships|pinned_lists)$",
                                                                    "list",        "documented"),
    ("GET",             r"^/2/lists/\{[^}]+\}/(followers|members)$",  "user",        "inferred"),
    ("GET",             r"/(followers|following)$",                 "user",        "documented"),
    ("GET",             r"/(liking_users|retweeted_by|buyers|members|affiliates)$",
                                                                    "user",        "inferred"),
    ("GET",             r"^/2/users(/by|/search)?$|^/2/users/\{[^}]+\}$", "user",   "documented"),
    ("GET",             r"^/2/tweets(/|$)(?!.*\b(analytics|label|compliance|webhooks|rules)\b)",
                                                                    "posts",       "documented"),
    ("GET",             r"/(liked_tweets|mentions|bookmarks|quote_tweets|retweets|reposts_of_me"
                        r"|notes_written|posts_eligible_for_notes|reverse_chronological)$",
                                                                    "posts",       "documented"),
    ("GET",             r"^/2/(lists|spaces)/\{[^}]+\}/tweets$",     "posts",       "documented"),
    ("GET",             r"^/2/news/",                               "note",        "inferred"),
]
_X_COMPILED = [(set(ms.split("|")), re.compile(rx), key, conf) for ms, rx, key, conf in X_ROUTE_RATES]


def _x_reserve(path: str, query: dict[str, dict]) -> dict | None:
    """The most resources one read can return, by the page size or the id list its spec declares.
    A page size without a documented default holds the largest default X documents elsewhere. A
    route with neither holds, and bills at most, one resource."""
    if "max_results" in query:
        size = query["max_results"]
        return {"rows": {"param": "query.max_results", "max": size["maximum"],
                         "default": {"value": size.get("default") or X_PAGE_DEFAULTS.get(path, 100), "source": "docs"}}}
    for name in ("ids", "usernames", "user_ids", "media_keys"):
        if name in query:
            return {"entities": {"from": f"query.{name}", "max": 100}}
    return None


def _x_cost(method: str, path: str, query: dict[str, dict]) -> dict:
    """The billing keys of one route. Nothing on X's v2 API is free to treg, so a route whose
    resource the card does not name takes the rate an unlisted route is billed at."""
    key = conf = None
    for methods, rx, k, c in _X_COMPILED:
        if method in methods and rx.search(path):
            key, conf = k, c
            break
    if key is None:
        key = X_FALLBACK_READ if method == "GET" else X_FALLBACK_WRITE
        conf = "inferred"
    value, ctype, unit = X_RATES[key]
    note = (f"X's rate card, {key.replace('_', ' ')}: ${value:g} "
            f"{'per resource returned' if ctype == 'per_result' else 'per request'}")
    if conf == "inferred":
        note = (f"X publishes no rate for this route's resource, so treg meters it at ${value:g} "
                f"{'per resource' if ctype == 'per_result' else 'per request'} — the same figure "
                f"the proxy falls back to") if key in (X_FALLBACK_READ, X_FALLBACK_WRITE) else \
               (f"{note}; which row applies is a judgement call, and this takes the dearer reading")
    out = {"price": {"value": _money(value), "currency": "USD", "per": 1, "unit": unit, "note": note},
           "provenance": {"source": "docs", "source_url": X_PRICING_URL, "checked": X_PRICE_CHECKED,
                          "confidence": conf}}
    if ctype == "per_call":
        return {**out, "bill": {"miss": "charged", "error": "charged"}}
    reserve = _x_reserve(path, query)
    return {**out,
            **({"reserve": reserve, "settle": {"count": {"path": "response.data"}}} if reserve else {}),
            "miss": {"when": [{"path": "response", "op": "present"},
                              {"any": [{"path": "response.data", "op": op} for op in ("absent", "empty")]}]}}


def _x_scopes(op: dict) -> list[str]:
    for sec in op.get("security") or []:
        for name, scopes in sec.items():
            if name.startswith("OAuth2User") and scopes:
                return list(scopes)
    return []


def ingest_x(refresh: bool) -> tuple[Path, dict]:
    provider = "x"
    spec = json.loads(fetch(X_OPENAPI, "x_openapi.json", refresh=refresh, headers=_JSON_HDR))
    skip = core_route_keys(provider)
    endpoints, gaps = [], 0
    for path, item in sorted((spec.get("paths") or {}).items()):
        for method, op in item.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete"):
                continue
            method = method.upper()
            if _route_key(method, path) in skip:
                continue
            opid = str(op.get("operationId") or "")
            slug = re.sub(r"(?<!^)(?=[A-Z])", "-", opid).lower() if opid else \
                re.sub(r"[^a-z0-9]+", "-", f"{method}-{path}".lower()).strip("-")
            summary = clean(op.get("summary") or "") or clean(op.get("description") or "") or opid
            scope = "own_account" if (method != "GET" or X_OWN.search(path)) else "any_account"
            entry: dict = {
                "id": slug_id(provider, slug),
                "platform": "x",
                "method": method,
                "path": path,
                "summary": summary[:400],
                "scope": scope,
                **_x_cost(method, path, {p["name"]: p.get("schema") or {} for p in op.get("parameters") or []
                                         if p.get("name") and p.get("in") == "query"}),
                "docs_url": "https://docs.x.com/x-api",
            }
            needed = _x_scopes(op)
            if needed and not set(needed) <= X_GRANTED:
                gaps += 1
                entry["scope_gap"] = ("treg's OAuth app does not request this; needs: "
                                      + ", ".join(sorted(set(needed) - X_GRANTED)))
            params = {}
            for p in op.get("parameters") or []:
                name = p.get("name")
                if not name:
                    continue
                e: dict = {"type": (p.get("schema") or {}).get("type", "string"),
                           "required": bool(p.get("required"))}
                note = clean(p.get("description") or "")
                if note:
                    e["note"] = note[:300]
                params.setdefault("path" if p.get("in") == "path" else "query", {})[name] = e
            inp: dict = {}
            if params.get("path"):
                inp["pathParams"] = params["path"]
            if params.get("query"):
                inp["queryParams"] = params["query"]
            if op.get("requestBody"):
                inp["bodyType"] = "json"
                inp["body"] = {"type": "object", "required": bool((op["requestBody"] or {}).get("required")),
                               "note": "JSON body; see the operation's reference for its fields"}
            if inp:
                entry["input"] = inp
            endpoints.append(entry)
    notes = [
        "",
        "Source: X's own OpenAPI document for the v2 API (api.twitter.com/2/openapi.json — the",
        "api.x.com host serves the same API). Its declared server is https://api.x.com, which is",
        "exactly OAuthProvider.base_url, so every path here is already relative to it.",
        "",
        f"SCOPE GAPS ARE THE STORY. treg's X app requests only {', '.join(sorted(X_GRANTED))};",
        f"{gaps} of these routes need something else — likes, follows, lists, spaces, mutes,",
        "blocks, DMs and media upload each have their own scope. They are listed",
        "rather than omitted, and the ingest prints the missing scopes: that list IS the decision of",
        "which scopes to add to the app.",
        "",
        "Beyond scopes, a route may still answer 403 on a project whose access the spec cannot",
        "express — the OpenAPI document lists the whole surface, not what one app may reach.",
        "",
        "EVERY ENTRY IS PRICED, AND NONE OF THEM ARE FREE. X bills the APP OWNER per use (prepaid",
        "credits, no plan tiers since Feb 2026), so a call on a registry connect spends treg's money",
        "and is metered from the team balance. Reads are per resource RETURNED — posts $0.005, users",
        "$0.010 — an own-account read is $0.001, and a write is $0.015 per request ($0.20 when a",
        "post's text carries a URL). The rates are documented; which one a route earns is read off",
        "the resource it returns, so routes returning a resource type X publishes no rate for are",
        "marked `confidence: inferred` at the post-read rate — the same figure the proxy's fallback",
        "charges, so the published price and the metered price cannot drift apart.",
        "",
        "scope: GET routes that read public data are `any_account`; writes and anything touching",
        "/me, DMs, bookmarks, blocks, mutes, compliance or usage are `own_account`.",
    ]
    return write_extended(provider, _oauth_source(
        "official openapi", [X_OPENAPI],
    ), endpoints, notes), {"scope_gaps": gaps}


# Meta publishes NO machine-readable spec for the Graph API — no OpenAPI, no discovery document,
# nothing versioned we could diff. The only source is the HTML reference index, one page per node
# type. Transcribing hundreds of routes from HTML is precisely what catalog.md step 1 warns
# against ("that is how typos ship"), so these three files are deliberately MODEST and
# hand-curated: the edges of the node types treg's scopes can actually reach, each one read off
# the official reference page for that node. Accuracy over volume.
#
# Every path is relative to base_url, which already ends in /v25.0 — do NOT prefix the version.
# Each tuple holds slug, method, path, summary, then the missing scope or an empty string.

META_GRAPH_DOCS = "https://developers.facebook.com/docs/graph-api/reference"

FACEBOOK_EDGES: list[tuple[str, str, str, str, str]] = [
    ("page", "GET", "/{page_id}",
     "The Page itself — name, category, about, fan_count, link, verification status, hours", ""),
    ("page-feed", "GET", "/{page_id}/feed",
     "The Page's feed: its own posts plus visitor posts, with message, created_time and attachments", ""),
    ("page-published-posts", "GET", "/{page_id}/published_posts",
     "Only the posts the Page itself published, including ones published via the API", ""),
    ("page-tagged", "GET", "/{page_id}/tagged",
     "Posts by other people that tagged this Page", ""),
    ("page-photos", "GET", "/{page_id}/photos",
     "Photos uploaded to the Page, with images, alt text and created_time", ""),
    ("page-albums", "GET", "/{page_id}/albums",
     "The Page's photo albums and their counts", ""),
    ("page-videos", "GET", "/{page_id}/videos",
     "Videos on the Page, with title, description, length and permalink", ""),
    ("page-live-videos", "GET", "/{page_id}/live_videos",
     "Live broadcasts on the Page, past and current, with status and viewer counts", ""),
    ("page-events", "GET", "/{page_id}/events",
     "Events the Page has created, with time, place and attendance counts", ""),
    ("page-ratings", "GET", "/{page_id}/ratings",
     "Recommendations and reviews left on the Page, with rating, review text and reviewer", ""),
    ("page-settings", "GET", "/{page_id}/settings",
     "The Page's own settings — messaging, tagging and visitor-post permissions", ""),
    ("page-roles", "GET", "/{page_id}/roles",
     "Who administers the Page and at what role level", "needs pages_manage_metadata"),
    ("page-conversations", "GET", "/{page_id}/conversations",
     "Messenger threads with the Page, with participants and updated_time",
     "needs pages_messaging and pages_read_user_content"),
    ("page-leadgen-forms", "GET", "/{page_id}/leadgen_forms",
     "Lead-ad forms attached to the Page, and their fields", "needs leads_retrieval"),
    ("page-instagram-accounts", "GET", "/{page_id}?fields=instagram_business_account",
     "The Instagram professional account linked to this Page — the id every Instagram call needs", ""),
    ("post", "GET", "/{post_id}",
     "A single post — message, created_time, permalink_url, attachments and privacy", ""),
    ("post-comments", "GET", "/{post_id}/comments",
     "Comments on a post, with message, from, like_count and comment_count", ""),
    ("post-likes", "GET", "/{post_id}/likes",
     "Who liked a post (summary=true gives just the total)", ""),
    ("post-reactions", "GET", "/{post_id}/reactions",
     "Reactions on a post broken down by type (LIKE, LOVE, WOW, ANGRY…)", ""),
    ("post-sharedposts", "GET", "/{post_id}/sharedposts",
     "The posts that shared this post", ""),
    ("post-insights", "GET", "/{post_id}/insights",
     "Per-post metrics — impressions, reach, engaged users, clicks, negative feedback", ""),
    ("post-update", "POST", "/{post_id}",
     "Edit a published post's message", ""),
    ("post-delete", "DELETE", "/{post_id}",
     "Delete one of the Page's posts", ""),
    ("comment-reply", "POST", "/{comment_id}/comments",
     "Reply to a comment as the Page", "needs pages_manage_engagement"),
    ("comment-delete", "DELETE", "/{comment_id}",
     "Delete a comment on the Page's content", "needs pages_manage_engagement"),
    ("comment-hide", "POST", "/{comment_id}?is_hidden=true",
     "Hide a comment on the Page's content", "needs pages_manage_engagement"),
]

INSTAGRAM_EDGES: list[tuple[str, str, str, str, str]] = [
    ("user-stories", "GET", "/{ig_user_id}/stories",
     "The account's stories from the last 24 hours", ""),
    ("user-live-media", "GET", "/{ig_user_id}/live_media",
     "The account's currently running live broadcasts", ""),
    ("user-tags", "GET", "/{ig_user_id}/tags",
     "Media where another account tagged this one in the photo", ""),
    ("user-mentioned-media", "GET", "/{ig_user_id}/mentioned_media",
     "Media whose caption @-mentions this account", ""),
    ("user-mentioned-comment", "GET", "/{ig_user_id}/mentioned_comment",
     "A comment that @-mentions this account, with its thread", ""),
    ("user-content-publishing-limit", "GET", "/{ig_user_id}/content_publishing_limit",
     "How many of the 100 API-published posts per 24-hour moving period (carousels count as one) this account has already used", ""),
    ("user-business-discovery", "GET", "/{ig_user_id}",
     "Read ANOTHER public professional account's followers, media count and recent posts", ""),
    ("user-recently-searched-hashtags", "GET", "/{ig_user_id}/recently_searched_hashtags",
     "The hashtags this account has looked up recently (the 30-per-week search quota)", ""),
    ("hashtag-search", "GET", "/ig_hashtag_search",
     "Resolve a hashtag name to its id — the first call of any hashtag lookup", ""),
    ("hashtag", "GET", "/{ig_hashtag_id}",
     "A hashtag's id and name", ""),
    ("hashtag-top-media", "GET", "/{ig_hashtag_id}/top_media",
     "The most popular public posts carrying a hashtag", ""),
    ("hashtag-recent-media", "GET", "/{ig_hashtag_id}/recent_media",
     "The most recent public posts carrying a hashtag", ""),
    ("media", "GET", "/{ig_media_id}",
     "A single post — caption, media_type, media_url, permalink, timestamp, like and comment counts", ""),
    ("media-children", "GET", "/{ig_media_id}/children",
     "The individual images or videos inside a carousel post", ""),
    ("comment", "GET", "/{ig_comment_id}",
     "A single comment — text, username, timestamp and like count", ""),
    ("comment-replies", "GET", "/{ig_comment_id}/replies",
     "The replies under a comment", ""),
    ("comment-reply-create", "POST", "/{ig_comment_id}/replies",
     "Reply to a comment as the account", ""),
    ("comment-hide", "POST", "/{ig_comment_id}",
     "Hide or unhide a comment on the account's own media", ""),
    ("comment-delete", "DELETE", "/{ig_comment_id}",
     "Delete a comment on the account's own media", ""),
    ("media-comment-create", "POST", "/{ig_media_id}/comments",
     "Comment on the account's own media", ""),
    ("user-product-appeal", "GET", "/{ig_user_id}/product_appeal",
     "The status of appeals against rejected shopping products", "needs instagram_shopping_tag_products"),
    ("catalog-product-search", "GET", "/{ig_user_id}/catalog_product_search",
     "Search the linked commerce catalog for products to tag in a post",
     "needs instagram_shopping_tag_products"),
]

META_ADS_EDGES: list[tuple[str, str, str, str, str]] = [
    ("me-businesses", "GET", "/me/businesses",
     "The Business Manager accounts this login belongs to", ""),
    ("business-owned-ad-accounts", "GET", "/{business_id}/owned_ad_accounts",
     "The ad accounts a Business Manager owns", ""),
    ("account", "GET", "/{ad_account_id}",
     "The ad account itself — name, currency, timezone, spend cap, amount_spent, account_status", ""),
    ("account-adsets", "GET", "/{ad_account_id}/adsets",
     "Every ad set in the account with budget, schedule, optimisation goal and targeting", ""),
    ("account-ads", "GET", "/{ad_account_id}/ads",
     "Every ad in the account with its creative, status and effective review status", ""),
    ("account-adcreatives", "GET", "/{ad_account_id}/adcreatives",
     "The creatives — body, title, image/video, link and call-to-action", ""),
    ("account-adimages", "GET", "/{ad_account_id}/adimages",
     "Images uploaded to the ad account, with hash, dimensions and permalink", ""),
    ("account-advideos", "GET", "/{ad_account_id}/advideos",
     "Videos uploaded to the ad account", ""),
    ("account-customaudiences", "GET", "/{ad_account_id}/customaudiences",
     "Custom and lookalike audiences with approximate size and delivery status", ""),
    ("account-customconversions", "GET", "/{ad_account_id}/customconversions",
     "Custom conversions defined on the account and their rules", ""),
    ("account-adspixels", "GET", "/{ad_account_id}/adspixels",
     "Meta pixels on the account and when each last fired", ""),
    ("account-adlabels", "GET", "/{ad_account_id}/adlabels",
     "Labels used to group campaigns, ad sets and ads", ""),
    ("account-adrules-library", "GET", "/{ad_account_id}/adrules_library",
     "Automated rules on the account — their conditions and actions", ""),
    ("account-activities", "GET", "/{ad_account_id}/activities",
     "The change log: who changed what on the account and when", ""),
    ("account-delivery-estimate", "GET", "/{ad_account_id}/delivery_estimate",
     "Estimated daily reach and bid range for a targeting spec, before you spend anything", ""),
    ("account-reachestimate", "GET", "/{ad_account_id}/reachestimate",
     "Estimated audience size for a targeting spec", ""),
    ("account-targetingsearch", "GET", "/{ad_account_id}/targetingsearch",
     "Search Meta's targeting taxonomy (interests, behaviours, demographics) by keyword", ""),
    ("account-targetingbrowse", "GET", "/{ad_account_id}/targetingbrowse",
     "Browse the targeting taxonomy as a tree", ""),
    ("account-targetingsuggestions", "GET", "/{ad_account_id}/targetingsuggestions",
     "Interests related to ones you already target", ""),
    ("campaign", "GET", "/{campaign_id}",
     "A single campaign — objective, status, budget, bid strategy and spend cap", ""),
    ("campaign-adsets", "GET", "/{campaign_id}/adsets",
     "The ad sets inside one campaign", ""),
    ("campaign-ads", "GET", "/{campaign_id}/ads",
     "The ads inside one campaign", ""),
    ("adset", "GET", "/{adset_id}",
     "A single ad set — targeting, schedule, budget, optimisation goal and billing event", ""),
    ("adset-ads", "GET", "/{adset_id}/ads",
     "The ads inside one ad set", ""),
    ("ad", "GET", "/{ad_id}",
     "A single ad — its creative, status, tracking specs and review status", ""),
    ("ad-previews", "GET", "/{ad_id}/previews",
     "A rendered preview of an ad in a given placement, as an iframe", ""),
    ("ad-leads", "GET", "/{ad_id}/leads",
     "The leads a lead ad has collected", "needs leads_retrieval"),
    ("campaign-create", "POST", "/{ad_account_id}/campaigns",
     "Create a campaign (objective, status, special ad categories)", "needs ads_management"),
    ("adset-create", "POST", "/{ad_account_id}/adsets",
     "Create an ad set (targeting, budget, schedule, optimisation goal)", "needs ads_management"),
    ("ad-create", "POST", "/{ad_account_id}/ads",
     "Create an ad from a creative inside an ad set", "needs ads_management"),
    ("adcreative-create", "POST", "/{ad_account_id}/adcreatives",
     "Create an ad creative", "needs ads_management"),
    ("campaign-update", "POST", "/{campaign_id}",
     "Update a campaign — pause it, rename it, change its budget", "needs ads_management"),
    ("adset-update", "POST", "/{adset_id}",
     "Update an ad set — pause it, change budget, schedule or targeting", "needs ads_management"),
    ("ad-update", "POST", "/{ad_id}",
     "Update an ad — pause it or swap its creative", "needs ads_management"),
]

META_PROVIDERS = {
    "facebook": ("facebook", FACEBOOK_EDGES, "pages_show_list, pages_read_engagement, read_insights"
                                             " (+ pages_manage_posts for the `post` capability)",
                 f"{META_GRAPH_DOCS}/page/"),
    "instagram": ("instagram", INSTAGRAM_EDGES,
                  "instagram_basic, instagram_manage_insights, pages_show_list, pages_read_engagement"
                  " (+ instagram_content_publish for `post`; instagram_manage_comments and "
                  "instagram_manage_messages for `manage`)",
                  "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference"),
    "meta-ads": ("meta-ads", META_ADS_EDGES, "ads_read, business_management"
                                             " (+ ads_management for the `manage` capability)",
                 "https://developers.facebook.com/docs/marketing-api/reference"),
}


def ingest_meta(service: str, refresh: bool) -> tuple[Path, dict]:
    platform, edges, granted, docs = META_PROVIDERS[service]
    # EXACT (method, path) dedup here, not the normalised one the Google ingesters use. On Graph the
    # node id IS the first path segment, so `/{post_id}/insights` and `/{page_id}/insights` differ
    # only by the placeholder NAME while being genuinely different endpoints — normalising would
    # silently drop post insights because the core file curates page insights. The paths below are
    # hand-written against the core files, so exact matching is enough.
    skip = core_routes(service)
    endpoints, gaps = [], 0
    for slug, method, path, summary, gap in edges:
        if (method.upper(), path) in skip:
            continue
        entry: dict = {
            "id": f"{service}.{slug}", "platform": platform,
            "method": method, "path": path, "summary": summary, "scope": "own_account",
            "price": {"value": "0", "currency": "USD", "unit": "call",
                      "note": "no per-call charge; counted against the app's Graph API rate limit"},
            "docs_url": docs,
        }
        if gap:
            gaps += 1
            entry["scope_gap"] = f"treg's OAuth app does not request this; {gap}"
        endpoints.append(entry)
    notes = [
        "",
        "META PUBLISHES NO SPEC. There is no OpenAPI document, no discovery document and no",
        "machine-readable index for the Graph API — the only source is the HTML reference, one page",
        "per node type. Hand-transcribing hundreds of routes out of HTML is how typos ship, so this",
        f"file is deliberately SHORT: {len(endpoints)} entries, each an edge of a node type this provider's scopes",
        "can actually reach, read off the official reference page linked in every docs_url. Accuracy",
        "over volume — assume the Graph surface is much larger than what is listed here.",
        "",
        "Paths are relative to base_url, which ALREADY ENDS IN /v25.0 — no entry repeats the version.",
        "Bumping the Graph version is a base_url change in oauth_providers.py, not an edit here.",
        "",
        f"treg's app requests {granted}.",
        f"{gaps} entr{'ies' if gaps != 1 else 'y'} need a scope beyond that. Meta gates most of those behind",
        "App Review with a screencast per permission, so a scope gap here is a product decision, not",
        "a config change.",
        "",
        "Graph ids are opaque and account-specific ({page_id}, {ad_account_id} — the latter includes",
        "its `act_` prefix), so nothing here carries a test_request; `treg connections resources`",
        "supplies the id for the connected account.",
    ]
    return write_extended(service, _oauth_source(
        "hand-curated from the official Graph API HTML reference (Meta publishes no machine-readable spec)",
        [docs, META_GRAPH_DOCS],
    ), endpoints, notes), {"scope_gaps": gaps}


INGESTERS.update({
    "google-search-console": ingest_google_search_console,
    "google-analytics": ingest_google_analytics,
    "google-tag-manager": ingest_google_tag_manager,
    "google-business-profile": ingest_google_business_profile,
    "youtube": ingest_youtube,
    "google-ads": ingest_google_ads,
    "x": ingest_x,
    "facebook": lambda refresh: ingest_meta("facebook", refresh),
    "instagram": lambda refresh: ingest_meta("instagram", refresh),
    "meta-ads": lambda refresh: ingest_meta("meta-ads", refresh),
})


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("providers", nargs="+", choices=[*INGESTERS, "all"])
    ap.add_argument("--refresh", action="store_true", help="re-download instead of using the cache")
    args = ap.parse_args(argv)

    names = list(INGESTERS) if "all" in args.providers else args.providers
    platforms = set(yaml.safe_load((CATALOG / "capabilities.yaml").read_text())["platforms"])
    rc = 0
    for name in names:
        print(f"{name}:", file=sys.stderr)
        path, _ = INGESTERS[name](args.refresh)
        data = yaml.safe_load(path.read_text())
        used = {}
        for ep in data["endpoints"]:
            platform = ep["capability"].split(".")[0] if ep.get("capability") else ep["platform"]
            used[platform] = used.get(platform, 0) + 1
        unknown = sorted(set(used) - platforms)
        print(f"  {len(data['endpoints'])} endpoint(s) → {path.relative_to(ROOT)}")
        print("  platforms: " + ", ".join(f"{k} ({v})" for k, v in sorted(used.items(), key=lambda kv: -kv[1])))
        if unknown:
            rc = 1
            print(f"  MISSING from capabilities.yaml platforms: {', '.join(unknown)}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
