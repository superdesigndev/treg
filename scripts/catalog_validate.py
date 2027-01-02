#!/usr/bin/env python3
"""Validate the endpoint catalog (src/treg/catalog/*.yaml) — schema shape + referential integrity.

Run from the repo root: `uv run python scripts/catalog_validate.py [service ...]`
Exit 0 = valid. Every violation prints one line: `<file>: <problem>`.

Checks (the success criteria from docs/context/architecture/catalog.md):
  - provider file's `provider` matches its filename and exists in treg.oauth_providers.REGISTRY
  - endpoint ids unique across the WHOLE catalog; id convention `<provider>.<capability>`; no `:`
    in an id, since `<id>:<variant>` names a call variant
  - `capability` exists in capabilities.yaml OR the file's own proposed_capabilities
  - a proposed capability is not already in capabilities.yaml and carries one description across
    files; WARN once endpoints of two providers use it (promote it), and WARN when two
    capabilities of one platform share a description (one job under two ids splits the comparison)
  - `platform` equals the capability's first segment and exists in capabilities.yaml platforms
  - required fields present; every row parses through the strict models the loader uses
  - a price confirmed (`provenance.checked`) more than 90 days ago is a WARN
  - `price.table` references declared inputs, `times` fields have a maximum, and the explicit
    fallback covers every row's maximum computable price
  - merged provider/endpoint `async` descriptors have exactly one poll mode and result mode,
    same-provider endpoint references and a dynamic-URL host allow-list
  - every tool row carries `added:`, the UTC day it reached main, as YYYY-MM-DD and not in the
    future (scripts/catalog_added.py writes it; its `--base` mode guards existing dates in CI)
  - WARN on a summary or note over its token limit and on every match of the reflection word list
    (scripts/catalog_text_reflect.txt) in a row's summary and notes, on every row, or with
    `--base REF` on the rows added or changed against REF (catalog-schema.md, "Summary and note")
  - a `verified` endpoint must have an existing example_response file, and every example file
    parses and stays under EXAMPLE_MAX_BYTES
  - an extended endpoint a verification run has touched claims exactly one non-empty state
    (verified | unverified | untestable | skipped), and an `untestable` one carries no
    test_request for a re-verify run to call it with anyway
  - no obvious credential leak (Authorization/token values) in any catalog file

Two tiers, two rule sets. `<provider>.yaml` holds hand-curated `tier: core` entries and every rule
above applies. `<provider>.extended.yaml` holds the machine-generated coverage tier written by
scripts/catalog_ingest.py: those entries need only id/platform/method/path/summary, and carry no
capability (nothing has been mapped to the taxonomy yet). Id-prefix, id-uniqueness, platform
integrity and the leak scan apply to BOTH — an extended entry that does declare a capability is
held to the core referential rules.

The evidence rule is deliberately tier-blind, and needed no loosening when the extended tier gained
generated `test_request`s and live verification (scripts/catalog_verify_extended.py): `verified`
means the same thing in both files, so in both it must be backed by an `example_response` file that
exists and a `test_request` to re-check it with. A tier decides how much is EXPECTED of an entry,
never what a claim on it is worth.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

import yaml

try:  # Running as a script puts `scripts/` on sys.path; importing in tests puts the repo root there.
    from catalog_added import base_texts, id_today  # type: ignore[import-not-found]
except ModuleNotFoundError:
    from scripts.catalog_added import base_texts, id_today

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "src" / "treg" / "catalog"
sys.path.insert(0, str(ROOT / "src"))
from treg.domain.catalog.store import EXAMPLE_MAX_BYTES  # noqa: E402
from treg.domain.suppression import links as result_links  # noqa: E402
from treg.domain import plugins  # noqa: E402
from treg.domain.catalog import outcome, params, schema, store  # noqa: E402
from treg.domain.catalog.schema import violations  # noqa: E402
from treg.domain.catalog.schema.paths import Leaf, leaves, parse_path  # noqa: E402
from treg.domain.catalog.schema.v2 import served_location  # noqa: E402

# A price is a perishable fact. Older than this and CI says so — a warning, not an error: a stale
# price is still the best number we have, and failing the build over the calendar would only teach
# people to bump the date without re-checking.
STALE_DAYS = 90
ENDPOINT_STATUSES = {"retired", "broken"}
ASYNC_PARAM_LOCATIONS = {"pathParams", "queryParams"}
_IDENT = r"[A-Za-z_][A-Za-z0-9_-]*"
JSON_PATH = re.compile(rf"(?:{_IDENT}|[0-9]+)(?:\.(?:{_IDENT}|[0-9]+))*")
# A `resource_ownership.produces` path may also take every list item with `*` (`tasks.*.id`).
PRODUCES_PATH = re.compile(rf"(?:{_IDENT}|[0-9]+|\*)(?:\.(?:{_IDENT}|[0-9]+|\*))*")
# the section heading an endpoint files under on its platform page — one lowercase word
DOMAIN = re.compile(r"[a-z][a-z0-9_]*")
HOST = re.compile(
    r"(?=.{1,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
    r"(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*"
)
REQUIRED = {
    "core": ("id", "capability", "method", "path", "summary"),
    "extended": ("id", "method", "path", "summary"),
}
# The four outcomes an extended endpoint can have once a verification run has touched it. They are
# mutually exclusive by construction, and an entry that has been through the pipeline must claim
# exactly one — "no state" reads as "never attempted", which is a different fact and a lie once a
# run has been over it.
STATES = ("verified", "unverified", "untestable", "skipped")
# a long token-looking literal anywhere in a catalog file is a leak until proven otherwise
LEAK = re.compile(r"(Bearer\s+[A-Za-z0-9+/_=-]{16,}|[A-Za-z0-9+/]{40,}={0,2})")
# ...but URL and API paths are also long runs of [A-Za-z0-9/], and the extended tier is thousands
# of them. Two things separate them from a credential: a path is built of short slash-separated
# segments, and those segments spell words ("dataforseo", "kolContentTags"). A base64 secret hits
# a `/` only about once per 64 characters, so at least one of its segments stays long and wordless.
WORDY = re.compile(r"[a-z]{8,}")


def looks_like_secret(match: str) -> bool:
    if match.lower().startswith("bearer"):
        return True
    return any(
        len(seg) >= 24 and not WORDY.search(seg) and any(c.isdigit() for c in seg)
        for seg in match.split("/")
    )



def fail(errors: list[str], where: str, msg: str) -> None:
    errors.append(f"{where}: {msg}")


def check_status_marker(ep: dict, where: str, endpoint_status: dict[str, str],
                        errors: list[str]) -> None:
    """Validate the migration marker and its cross-catalog successor reference."""
    status = str(ep.get("status") or "").strip()
    note = str(ep.get("status_note") or "").strip()
    successor = str(ep.get("superseded_by") or "").strip()
    if status and status not in ENDPOINT_STATUSES:
        fail(errors, where, f"status '{status}' not one of {sorted(ENDPOINT_STATUSES)}")
    if status and not note:
        fail(errors, where, "status requires a non-empty status_note explaining the retirement")
    if not status and note:
        fail(errors, where, "status_note requires status: retired or status: broken")
    if not status and successor:
        fail(errors, where, "superseded_by requires status: retired or status: broken")
    if not successor:
        return
    if successor == ep.get("id"):
        fail(errors, where, "superseded_by cannot point to the endpoint itself")
    elif successor not in endpoint_status:
        fail(errors, where, f"superseded_by target '{successor}' is not a catalog endpoint id")
    elif endpoint_status[successor]:
        fail(errors, where, f"superseded_by target '{successor}' is itself "
                            f"{endpoint_status[successor]} — replacements must be live")


def check_example_file(path: Path, where: str, errors: list[str]) -> None:
    if not path.is_file():
        return
    size = path.stat().st_size
    if size > EXAMPLE_MAX_BYTES:
        fail(errors, where, f"example_response is {size} bytes, over {EXAMPLE_MAX_BYTES}; shrink it "
                            f"the way catalog_verify.py --write does")
    try:
        json.loads(path.read_text())
    except ValueError:
        fail(errors, where, "example_response is not valid JSON")


def _as_date(value) -> dt.date | None:
    """`checked: 2026-07-28` parses as a date; quoted, it stays a string. Accept both, reject prose."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


def check_added(ep: dict, where: str, errors: list[str]) -> None:
    added = ep.get("added")
    day = _as_date(added) if added is not None else None
    if day is None or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(added)):
        fail(errors, where, "missing or invalid `added:` (the UTC day the tool reached main, "
                            "YYYY-MM-DD); run `uv run python scripts/catalog_added.py` to add today's")
    elif day > dt.datetime.now(dt.UTC).date():
        fail(errors, where, f"`added: {added}` is in the future; it is the UTC day the tool reached main")


# No tokenizer is a dependency: a token is a run of letters and digits or one CJK character;
# punctuation is not counted.
SUMMARY_TOKENS = 50
NOTE_TOKENS = 75
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
TOKEN = re.compile(rf"[{_CJK}]|[^\W_{_CJK}]+")
REFLECT_FILE = ROOT / "scripts" / "catalog_text_reflect.txt"


def tokens(text: str) -> int:
    return len(TOKEN.findall(text))


def reflect_entries(path: Path = REFLECT_FILE) -> list[tuple[str, re.Pattern, str]]:
    """(entry, pattern, reason) for every line of the reflection word list."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry, _, reason = line.partition("  # ")
        entry = entry.strip()
        if entry.startswith("re:"):
            pattern = re.compile(entry[3:], re.I)
        else:
            words = r"\s+".join(map(re.escape, entry.split()))
            pattern = re.compile(rf"(?<!\w){words}(?!\w)", re.I)
        out.append((entry, pattern, reason.strip()))
    return out


def _param_notes(input_schema: object) -> list[tuple[str, str]]:
    """(where, text) of every note in a row's `input`: its own, a location's, every parameter's."""
    if not isinstance(input_schema, dict):
        return []
    out = [("input.note", input_schema["note"])] if isinstance(input_schema.get("note"), str) else []
    def walk(specs: object, prefix: str) -> None:
        for name, spec in (specs or {}).items() if isinstance(specs, dict) else ():
            if isinstance(spec, dict):
                if isinstance(spec.get("note"), str):
                    out.append((f"{prefix}.{name}.note", spec["note"]))
                walk(spec.get("properties"), f"{prefix}.{name}")
    for location in ("pathParams", "queryParams", "headers", "body"):
        block = input_schema.get(location)
        if not isinstance(block, dict):
            continue
        if isinstance(block.get("note"), str):
            out.append((f"input.{location}.note", block["note"]))
        if isinstance(block.get("properties"), dict):
            walk(block["properties"], f"input.{location}")
        elif not isinstance(block.get("type"), str):
            walk(block, f"input.{location}")
    return out


def _charge_notes(ep: dict) -> list[tuple[str, str]]:
    out = []
    for key in ("cost", "price"):
        block = ep.get(key)
        if isinstance(block, dict):
            if isinstance(block.get("note"), str):
                out.append((f"{key}.note", block["note"]))
            fallback = block.get("fallback")
            if isinstance(fallback, dict) and isinstance(fallback.get("note"), str):
                out.append((f"{key}.fallback.note", fallback["note"]))
    return out


def check_row_text(ep: dict, where: str, warnings: list[str],
                   reflect: list[tuple[str, re.Pattern, str]]) -> None:
    """Warn on a summary or note over its token limit and on every reflection-list match in the
    row's caller-facing text (catalog-schema.md "Summary and note")."""
    prose = [(key, ep[key]) for key in ("summary", "note") if isinstance(ep.get(key), str)]
    for key, limit in (("summary", SUMMARY_TOKENS), ("note", NOTE_TOKENS)):
        if isinstance(ep.get(key), str) and (n := tokens(ep[key])) > limit:
            fail(warnings, where, f"{key} is {n} tokens, over {limit}")
    for field, text in [*prose, *_param_notes(ep.get("input")), *_charge_notes(ep)]:
        for entry, pattern, reason in reflect:
            if m := pattern.search(text):
                fail(warnings, where, f"{field} says {m.group(0)!r} ({entry}){': ' + reason if reason else ''}")


def _catalog_rows(texts) -> dict[str, dict]:
    """id -> the row as written."""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    docs = (yaml.load(text, Loader=loader) for text in texts)
    return {str(ep["id"]): ep for doc in docs if isinstance(doc, dict)
            for ep in doc.get("endpoints") or [] if isinstance(ep, dict) and ep.get("id")}


def changed_since(base: str) -> set[str]:
    """The ids of the rows added or changed against `base`."""
    today = id_today(CATALOG)
    before = {today(eid): row for eid, row in _catalog_rows(base_texts(base, CATALOG).values()).items()}
    after = _catalog_rows(p.read_text() for p in sorted(CATALOG.glob("*.yaml")))
    return {eid for eid, ep in after.items() if before.get(eid) != ep}


def _input_fields(input_schema: object) -> dict[str, dict]:
    """Flatten request fields to location-qualified dotted paths used by price tables."""
    if not isinstance(input_schema, dict):
        return {}
    fields: dict[str, dict] = {}
    for location in ("pathParams", "queryParams", "headers", "body"):
        block = input_schema.get(location)
        if not isinstance(block, dict):
            continue
        if isinstance(block.get("properties"), dict):
            block = block["properties"]
        def add_fields(items: dict, prefix: str) -> None:
            for name, spec in items.items():
                if not isinstance(spec, dict):
                    continue
                field = f"{prefix}.{name}"
                fields.setdefault(field, spec)
                nested = spec.get("properties")
                if isinstance(nested, dict):
                    add_fields(nested, field)

        for name, spec in block.items():
            if isinstance(spec, dict):
                field = f"{location}.{name}"
                fields.setdefault(field, spec)
                nested = spec.get("properties")
                if isinstance(nested, dict):
                    add_fields(nested, field)
    return fields


def _finite_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def check_param_specs(ep: dict, where: str, errors: list[str]) -> None:
    """Every parameter declaration is in the one vocabulary (`catalog.params.declaration_errors`),
    except a location the violation list records as refused data."""
    inp = ep.get("input")
    if not isinstance(inp, dict):
        return
    refused = {path for (at, path) in violations.load().rejected if at == ep.get("id")}
    for location in ("queryParams", "pathParams", "headers", "body"):
        block = inp.get(location)
        if not isinstance(block, dict) or not block or f"input.{location}" in refused:
            continue
        if location == "body" and ("properties" in block or not all(isinstance(v, dict) for v in block.values())):
            errors_at = params.declaration_errors(block, "input.body")
        else:
            errors_at = [e for name, spec in block.items()
                         for e in params.declaration_errors(spec, f"input.{location}.{name}")]
        for message in errors_at:
            fail(errors, where, message)


def check_fixed(ep: dict, where: str, errors: list[str]) -> None:
    """`fixed: true` is read only on a top-level query parameter of a row without a body, where it
    names the one value its enum holds."""
    def marked(spec: object, at: str) -> list[str]:
        if not isinstance(spec, dict):
            return []
        nested = {**(spec["properties"] if isinstance(spec.get("properties"), dict) else {}), "[]": spec.get("items")}
        return ([at] if "fixed" in spec else []) + [m for n, s in nested.items() for m in marked(s, f"{at}.{n}")]

    inp = ep.get("input") or {}
    body = inp.get("body")
    blocks = [(f"input.{slot}.{name}", spec) for slot in ("queryParams", "pathParams", "headers")
              for name, spec in (inp.get(slot) or {}).items()]
    fields, whole = params.body_fields(body)
    blocks += [(f"input.body.{name}", spec) for name, spec in fields.items()] + [("input.body", whole)]
    for at in [mark for path, spec in blocks for mark in marked(spec, path)]:
        name = at.removeprefix("input.queryParams.")
        spec = (inp.get("queryParams") or {}).get(name)
        if not isinstance(spec, dict):
            fail(errors, where, f"{at}: fixed belongs to a top-level query parameter")
        elif spec["fixed"] is not True or len(spec.get("enum") or []) != 1 or spec.get("type") != "string":
            fail(errors, where, f"{at}: fixed is true, on a string whose enum holds one value")
        elif body:
            fail(errors, where, f"{at}: a row with a fixed query parameter takes no body")


def check_strict_query(ep: dict, where: str, errors: list[str]) -> None:
    if "strict_query" not in ep:
        return
    if type(ep["strict_query"]) is not bool:
        fail(errors, where, "strict_query must be a boolean")
    if ep["strict_query"] is not True:
        return
    inp = ep.get("input") or {}
    fields = inp.get("queryParams") or {}
    path_fields = inp.get("pathParams") or {}
    if ep.get("method") not in {"GET", "POST"} or not isinstance(fields, dict) or not isinstance(path_fields, dict) \
            or not (fields or path_fields):
        fail(errors, where, "strict_query requires a GET or POST with declared queryParams or pathParams")
        return
    if inp.get("body"):
        fail(errors, where, "strict_query cannot use body inputs")
    placeholders = set(re.findall(r"{(\w+)}", str(ep.get("path", ""))))
    if placeholders != set(path_fields):
        fail(errors, where, "strict_query pathParams must match path placeholders")
    for name, spec in (fields | path_fields).items():
        if not isinstance(spec, dict):
            fail(errors, where, f"strict query field {name} must be a mapping")


def check_strict_body(ep: dict, where: str, errors: list[str]) -> None:
    if "strict_body" not in ep:
        return
    if ep["strict_body"] is not True:
        fail(errors, where, "strict_body must be true when present")
        return
    fields = (ep.get("input") or {}).get("body")
    arrays = [
        spec for spec in (fields or {}).values()
        if isinstance(spec, dict) and params.takes_list(spec)
    ]
    if ep.get("method") not in {"POST", "PUT", "PATCH"} or not arrays:
        fail(errors, where, "strict_body requires a body method with a declared array field")
        return
    for spec in arrays:
        minimum, maximum = spec.get("minItems"), spec.get("maxItems")
        if not isinstance(minimum, int) or not isinstance(maximum, int) or minimum > maximum:
            fail(errors, where, "strict_body array fields require valid integer minItems/maxItems bounds")


def check_body_allowlist(ep: dict, where: str, errors: list[str]) -> None:
    if "body_allowlist" not in ep:
        return
    fields = (ep.get("input") or {}).get("body")
    if ep["body_allowlist"] is not True:
        fail(errors, where, "body_allowlist must be true when present")
    elif ep.get("method") not in {"POST", "PUT", "PATCH"} or not isinstance(fields, dict) or not fields:
        fail(errors, where, "body_allowlist requires a body method with declared body fields")
    for name, spec in (fields if isinstance(fields, dict) else {}).items():
        if not isinstance(spec, dict):
            continue
        for rule in ("item_required_all", "item_required_any"):
            if rule not in spec:
                continue
            values = spec[rule]
            if (spec.get("type") != "array" or (spec.get("items") or {}).get("type") != "object"
                    or not isinstance(values, list) or not values
                    or any(not isinstance(value, str) or not value.strip() for value in values)
                    or len(values) != len(set(values))):
                fail(errors, where, f"body.{name}.{rule} requires distinct field names on an array of objects")


def _schema_nodes(input_schema: object):
    """(spec, path) for every parameter declaration in an input schema: each query, path, header
    and body field, then their `properties` and `items`, never values (examples, defaults,
    enums), which keep the upstream's own words."""
    def walk(spec: object, path: str):
        if not isinstance(spec, dict):
            return
        yield spec, path
        properties = spec.get("properties")
        for name, child in (properties if isinstance(properties, dict) else {}).items():
            yield from walk(child, f"{path}.properties.{name}")
        yield from walk(spec.get("items"), f"{path}.items")

    if not isinstance(input_schema, dict):
        return
    for section in ("queryParams", "pathParams", "headers"):
        fields = input_schema.get(section)
        for name, spec in (fields if isinstance(fields, dict) else {}).items():
            yield from walk(spec, f"input.{section}.{name}")
    body = input_schema.get("body")
    if not isinstance(body, dict):
        return
    if isinstance(body.get("properties"), dict) or not all(isinstance(v, dict) for v in body.values()):
        yield from walk(body, "input.body")
        return
    for name, spec in body.items():
        yield from walk(spec, f"input.body.{name}")


def check_formerly(ep: dict, where: str, errors: list[str]) -> None:
    """`formerly` names top-level body keys an earlier version of the tool took with the same
    meaning, so a body_allowlist refusal can say where each one goes now. Only a property of a
    declared body field that takes an object, on a body_allowlist row, carries it, so the move it
    suggests is a body the row accepts; each old key goes to one place."""
    fields = (ep.get("input") or {}).get("body")
    fields = fields if isinstance(fields, dict) else {}
    allowed: set[int] = set()
    if ep.get("body_allowlist") is True:
        for spec in fields.values():
            properties = spec.get("properties") if isinstance(spec, dict) else None
            if "object" not in params.types_of(spec if isinstance(spec, dict) else None):
                continue
            for prop_spec in (properties if isinstance(properties, dict) else {}).values():
                if isinstance(prop_spec, dict):
                    allowed.add(id(prop_spec))
    claimed: dict[str, str] = {}
    for spec, path in _schema_nodes(ep.get("input")):
        if "formerly" not in spec:
            continue
        values = spec["formerly"]
        if id(spec) not in allowed:
            fail(errors, where, f"{path}.formerly belongs only on a property of a body field "
                                "of a body_allowlist row")
        elif (not isinstance(values, list) or not values
              or any(not isinstance(value, str) or not value.strip() for value in values)
              or len(values) != len(set(values))):
            fail(errors, where, f"{path}.formerly must list distinct key names")
        else:
            for value in values:
                if value in fields:
                    fail(errors, where, f"{path}.formerly names {value}, a declared body field")
                elif value in claimed:
                    fail(errors, where, f"{path}.formerly names {value}, already {claimed[value]}")
                else:
                    claimed[value] = path


def check_platform_request(rule: object, input_schema: object, where: str,
                           errors: list[str]) -> None:
    """Platform-only fixed request values, each one its field declares on every tier, written as
    the declared type; a path or query pin may list the values allowed. BYOK input remains an
    upstream contract."""
    if not isinstance(rule, dict) or not rule:
        fail(errors, where, "platform_request must be a non-empty mapping")
        return
    fields = _input_fields(input_schema)
    for path, value in rule.items():
        if value is None:
            if (not isinstance(path, str) or not path.startswith(("queryParams.", "headers.", "body."))
                    or path in ("queryParams.", "headers.", "body.")):
                fail(errors, where, "platform_request null (must be absent) applies to a query parameter, "
                                    "a header or a body field only")
            elif path.startswith("body.") and fields.get(path) is None:
                fail(errors, where, "platform_request null on a body field names a declared body field")
            continue
        spec = fields.get(path) if isinstance(path, str) else None
        if (not isinstance(path, str)
                or not path.startswith(("body.", "headers.", "queryParams.", "pathParams.")) or spec is None):
            fail(errors, where, "platform_request must name a declared body, header, query or path field")
            continue
        values = value if isinstance(value, list) and path.startswith(("queryParams.", "pathParams.")) else [value]
        if not values or any(not any(params.holds(kind, one) for kind in params.types_of(spec))
                             or params.refusal(spec, one) for one in values):
            fail(errors, where, "platform_request value must be one its field declares, written as its "
                                "type, or for a path or query field a non-empty list of them")


def check_path_enum_pins(ep: dict, where: str, errors: list[str]) -> None:
    """A path enum on a row treg's key can serve is that key's pin, so it is written as a
    `platform_request` path pin; the enum alone binds treg's key only once the parameter check
    refuses."""
    if (ep.get("scope") == "own_account" or ep.get("kind") == "account"
            or ep.get("platform_blocked") or ep.get("status")):
        return
    pins = ep.get("platform_request") if isinstance(ep.get("platform_request"), dict) else {}
    path_params = (ep.get("input") or {}).get("pathParams") or {}
    for name, spec in path_params.items() if isinstance(path_params, dict) else ():
        if isinstance(spec, dict) and "enum" in spec and f"pathParams.{name}" not in pins:
            fail(errors, where, f"pathParams.{name} declares an enum without a platform_request "
                                f"pathParams.{name} pin for treg's key")


def check_team_label(rule: object, input_schema: object, where: str, errors: list[str]) -> None:
    """Fields that must carry the calling team's label on treg's key: declared string fields."""
    fields = _input_fields(input_schema)
    if not isinstance(rule, list) or not rule or len(set(map(str, rule))) != len(rule):
        fail(errors, where, "team_label must be a non-empty list of distinct field paths")
        return
    for path in rule:
        spec = fields.get(path) if isinstance(path, str) else None
        if (not isinstance(path, str) or spec is None
                or not path.startswith(("body.", "headers.", "queryParams.", "pathParams."))
                or spec.get("type") != "string"):
            fail(errors, where, "team_label must name declared string body, header, query or path fields")


def check_caller_email(rule: object, input_schema: object, where: str, errors: list[str]) -> None:
    """Fields that may only carry the caller's own email on treg's key: declared string fields."""
    fields = _input_fields(input_schema)
    if not isinstance(rule, list) or not rule or len(set(map(str, rule))) != len(rule):
        fail(errors, where, "caller_email must be a non-empty list of distinct field paths")
        return
    for path in rule:
        spec = fields.get(path) if isinstance(path, str) else None
        if (not isinstance(path, str) or spec is None
                or not path.startswith(("body.", "headers.", "queryParams."))
                or spec.get("type") != "string"):
            fail(errors, where, "caller_email must name declared string body, header or query fields")


def _price_is_free(price: object) -> bool:
    if not isinstance(price, dict) or price.get("value") is None:
        return False
    try:
        return Decimal(str(price["value"])) == 0
    except InvalidOperation:
        return False


def check_platform_auth(ep: dict, where: str, errors: list[str]) -> None:
    """Anonymous platform fallback is intentionally narrow: proven public GETs that cost zero."""
    mode = ep.get("platform_auth")
    if mode is None:
        return
    if mode != "anonymous":
        fail(errors, where, "platform_auth must be 'anonymous'")
        return
    if ep.get("method") != "GET":
        fail(errors, where, "platform_auth anonymous requires GET")
    if not _price_is_free(ep.get("price")):
        fail(errors, where, "platform_auth anonymous requires price.value '0'")
    if not ep.get("verified"):
        fail(errors, where, "platform_auth anonymous requires live verification")
    if ep.get("scope", "any_account") != "any_account" or ep.get("kind") == "account":
        fail(errors, where, "platform_auth anonymous cannot expose an own-account endpoint")
    if (ep.get("authorization_methods")
            or ep.get("required_scopes") or ep.get("required_resource")):
        fail(errors, where, "platform_auth anonymous cannot require provider authorization")
    if ep.get("async") or ep.get("resource_ownership"):
        fail(errors, where, "platform_auth anonymous cannot create or retrieve shared async resources")


def check_public_provider_row(ep: dict, provider, where: str, errors: list[str]) -> None:
    """A public provider (`auth_kind="public"`) has nothing to connect, so a row it does not serve
    keyless is unreachable: every one is `platform_auth: anonymous` (and so, by `check_platform_auth`,
    a verified free read-only GET)."""
    if getattr(provider, "auth_kind", "") == "public" and ep.get("platform_auth") != "anonymous":
        fail(errors, where, "a public provider's every row must be platform_auth: anonymous")


def _check_table_when(when: dict, fields: dict, prior_conditions: list[dict], where: str,
                      errors: list[str]) -> None:
    """Check equality maps for shadowed rows and impossible comparisons."""
    for previous in prior_conditions:
        if all(field in when and when[field] == value for field, value in previous.items()):
            fail(errors, where, "when is shadowed by an earlier subset row")
            break
    prior_conditions.append(when)
    for field, expected in when.items():
        spec = fields.get(str(field))
        if spec is None:
            fail(errors, where, f"when field '{field}' is not declared in input")
        elif isinstance(expected, (dict, list)) or expected is None:
            fail(errors, where, f"when field '{field}' must compare a scalar value")
        elif isinstance(expected, float) and not math.isfinite(expected):
            fail(errors, where, f"when field '{field}' must compare a finite number")
        else:
            if isinstance(spec.get("enum"), list) and expected not in spec["enum"]:
                fail(errors, where, f"when value {expected!r} is not in input enum for '{field}'")
            if _finite_number(expected):
                lower = spec.get("min")
                upper = spec.get("max")
                if _finite_number(lower) and float(expected) < float(lower):
                    fail(errors, where, f"when value {expected!r} is below input min for '{field}'")
                if _finite_number(upper) and float(expected) > float(upper):
                    fail(errors, where, f"when value {expected!r} is above input max for '{field}'")


def _table_upper(row: dict, fields: dict, where: str, errors: list[str]) -> int | float | None:
    """The largest multiplier a table row admits, or one for a flat price."""
    if "times" not in row:
        if "times_min" in row:
            fail(errors, where, "times_min is only valid on a row with times")
        return 1
    times = row["times"]
    if not isinstance(times, str) or not times.strip():
        fail(errors, where, "times must name an input field")
        return None
    spec = fields.get(times)
    if spec is None:
        fail(errors, where, f"times field '{times}' is not declared in input")
        return None
    listed = spec.get("type") == "array"
    upper = spec.get("maxItems" if listed else "max")
    if (listed and not _finite_number(upper)) or spec.get("type") not in ("array", "integer", "number"):
        fail(errors, where, f"times field '{times}' must be numeric or a list with maxItems")
        return None
    if not _finite_number(upper) or upper <= 0:
        fail(errors, where, f"times field '{times}' must declare a positive input max")
        return None
    if "times_min" in row:
        low = row["times_min"]
        field_min = spec.get("minItems" if listed else "min")
        if (not _finite_number(low) or low <= 0 or low > upper
                or (_finite_number(field_min) and low < field_min)):
            fail(errors, where, "times_min must be a number within the times field's declared range")
    return upper


def check_async_descriptor(descriptor: object, where: str, provider: str,
                           endpoint_index: dict[str, dict], errors: list[str]) -> None:
    """Validate the effective (provider defaults + endpoint overrides) async descriptor."""
    if not isinstance(descriptor, dict):
        fail(errors, where, "async must be a mapping")
        return
    extra = set(descriptor) - {"id_from", "poll", "status", "result", "interval", "max_age",
                               "terminal_on_submission", "pending_response",
                               "answered_on_submission"}
    if extra:
        fail(errors, where, f"async has unknown keys: {sorted(extra)}")
    if not isinstance(descriptor.get("id_from"), str) or not JSON_PATH.fullmatch(descriptor["id_from"]):
        fail(errors, where, "async.id_from must be a dotted JSON path")
    pending = descriptor.get("pending_response")
    if pending is not None:
        if not isinstance(pending, dict) or set(pending) != {"status", "path", "equals"}:
            fail(errors, where, "async.pending_response requires exactly status, path, equals")
        elif (not isinstance(pending["status"], int) or isinstance(pending["status"], bool)
              or not 400 <= pending["status"] <= 599
              or not isinstance(pending["path"], str) or not JSON_PATH.fullmatch(pending["path"])
              or not isinstance(pending["equals"], (str, int)) or isinstance(pending["equals"], bool)
              or not str(pending["equals"]).strip()):
            fail(errors, where, "async.pending_response needs a 4xx/5xx status, JSON path, and value")

    def check_param(value: object, label: str, target: dict | None, *, fetch: bool = False) -> None:
        expected = {"in", "name", "value_from"} if fetch else {"in", "name"}
        if not isinstance(value, dict) or set(value) != expected:
            suffix = " and value_from" if fetch else ""
            fail(errors, where, f"{label} requires exactly in, name{suffix}")
            return
        location, field = value.get("in"), value.get("name")
        locations = ASYNC_PARAM_LOCATIONS if fetch else ASYNC_PARAM_LOCATIONS | {"body"}
        if location not in locations or not isinstance(field, str) or not field.strip():
            fail(errors, where, f"{label} must name an input field in "
                                + ("pathParams or queryParams" if fetch else "pathParams, queryParams or body"))
        elif target is not None and f"{location}.{field}" not in _input_fields(target.get("input")):
            fail(errors, where, f"{label} target does not declare input field '{location}.{field}'")
        elif target is not None:
            # The declared location must agree with the target path: a pathParams id needs exactly
            # one `{name}` placeholder, a queryParams id none - the worker substitutes by location.
            marker, path = "{" + field + "}", str(target.get("path") or "")
            if location == "pathParams" and path.count(marker) != 1:
                fail(errors, where, f"{label} pathParams '{field}' needs exactly one {marker} in the target path")
            if location == "queryParams" and marker in path:
                fail(errors, where, f"{label} queryParams '{field}' must not appear as {marker} in the target path")
            # A body id is POSTed (Icypeas reads a search by `{"id": ...}`); every other id is a GET.
            method = "POST" if location == "body" else "GET"
            if target.get("method") != method:
                fail(errors, where, f"{label} '{field}' target must use {method}"
                                    + (" to read a body id" if location == "body" else ""))
        if fetch and (not isinstance(value.get("value_from"), str)
                      or not JSON_PATH.fullmatch(value["value_from"])):
            fail(errors, where, f"{label}.value_from must be a dotted terminal-response JSON path")

    def target_for(endpoint_id: str, label: str) -> dict | None:
        target = endpoint_index.get(endpoint_id)
        if target is None or target.get("provider") != provider:
            fail(errors, where, f"{label} '{endpoint_id}' must be an existing same-provider catalog id")
            return None
        if target.get("kind") != "utility":
            fail(errors, where, f"{label} '{endpoint_id}' must have kind utility")
        if str(target.get("status") or "").strip():
            fail(errors, where, f"{label} '{endpoint_id}' is marked {target['status']!r}; a descriptor "
                                "cannot depend on a retired or broken row")
        if target.get("method") not in ("GET", "POST"):
            fail(errors, where, f"{label} '{endpoint_id}' must use GET")
        return target

    poll = descriptor.get("poll")
    if not isinstance(poll, dict):
        fail(errors, where, "async.poll must be a mapping")
    else:
        modes = [key for key in ("endpoint", "url_from")
                 if isinstance(poll.get(key), str) and poll[key].strip()]
        if len(modes) != 1:
            fail(errors, where, "async.poll needs exactly one of endpoint or url_from")
        if modes == ["endpoint"]:
            target = str(poll["endpoint"])
            target_ep = target_for(target, "async.poll.endpoint")
            if set(poll) != {"endpoint", "param"}:
                fail(errors, where, "async.poll endpoint mode allows only endpoint and param")
            check_param(poll.get("param"), "async.poll endpoint mode", target_ep)
        elif modes == ["url_from"]:
            if set(poll) != {"url_from", "url_hosts"}:
                fail(errors, where, "async.poll url_from mode allows only url_from and url_hosts")
            if not isinstance(poll.get("url_from"), str) or not JSON_PATH.fullmatch(poll["url_from"]):
                fail(errors, where, "async.poll.url_from must be a dotted JSON path")
            hosts = poll.get("url_hosts")
            if (not isinstance(hosts, list) or not hosts
                    or any(not isinstance(host, str) or not HOST.fullmatch(host) for host in hosts)):
                fail(errors, where, "async.poll.url_from requires non-empty url_hosts")

    # A task bounded by `max_age` always ends, so it may have no failure word.
    bounded = "max_age" in descriptor
    status = descriptor.get("status")
    if not isinstance(status, dict):
        fail(errors, where, "async.status must be a mapping")
    else:
        if set(status) - {"path", "progress", "success", "failure", "billed_failure"} \
                or not ({"path", "success"} | (set() if bounded else {"failure"})).issubset(status):
            fail(errors, where, "async.status requires path, success, failure (optional with max_age), "
                                "and optionally progress and billed_failure")
        if not isinstance(status.get("path"), str) or not JSON_PATH.fullmatch(status["path"]):
            fail(errors, where, "async.status.path must be a dotted JSON path")
        success, failure = status.get("success"), status.get("failure")
        progress, billed_failure = status.get("progress"), status.get("billed_failure")
        for name, values in (("progress", progress), ("success", success), ("failure", failure),
                             ("billed_failure", billed_failure)):
            if values is None and (name in {"progress", "billed_failure"}
                                   or (name == "failure" and bounded)):
                continue
            if not isinstance(values, list) or (name == "success" and not values) \
                    or (name in {"progress", "billed_failure"} and not values):
                fail(errors, where, f"async.status.{name} must be a non-empty list")
            elif any(isinstance(value, (dict, list)) or value is None
                     or not str(value).strip() for value in values):
                fail(errors, where, f"async.status.{name} values must be non-empty strings or numbers")
        groups = [values for values in (progress, success, failure, billed_failure)
                  if isinstance(values, list)]
        if sum(len({str(value) for value in values}) for values in groups) != \
                len(set().union(*({str(value) for value in values} for values in groups))):
            fail(errors, where, "async.status groups must not overlap")
        if not failure and not billed_failure and not bounded:
            fail(errors, where, "async.status needs failure or billed_failure terminal values, "
                                "or max_age to end the task")

    result = descriptor.get("result")
    if not isinstance(result, dict):
        fail(errors, where, "async.result must be a mapping")
    else:
        modes = [key for key in ("path", "fetch")
                 if isinstance(result.get(key), str) and result[key].strip()]
        if len(modes) != 1:
            fail(errors, where, "async.result needs exactly one of path or fetch")
        if modes == ["fetch"]:
            target = str(result["fetch"])
            target_ep = target_for(target, "async.result.fetch")
            if set(result) - {"fetch", "fetch_param", "ttl_note"}:
                fail(errors, where, "async.result fetch mode allows only fetch, fetch_param, and ttl_note")
            check_param(result.get("fetch_param"), "async.result fetch mode", target_ep, fetch=True)
        elif modes == ["path"]:
            if set(result) - {"path", "ttl_note"}:
                fail(errors, where, "async.result path mode allows only path and ttl_note")
            if not isinstance(result.get("path"), str) or not JSON_PATH.fullmatch(result["path"]):
                fail(errors, where, "async.result.path must be a dotted JSON path")
        if "ttl_note" in result and (not isinstance(result.get("ttl_note"), str)
                                     or not result["ttl_note"].strip()):
            fail(errors, where, "async.result.ttl_note must be non-empty when present")

    interval = descriptor.get("interval")
    if not _finite_number(interval) or interval <= 0:
        fail(errors, where, "async.interval must be a positive finite number of seconds")
    if "max_age" in descriptor and (not _finite_number(descriptor["max_age"])
                                    or not 0 < descriptor["max_age"] <= 86400):
        fail(errors, where, "async.max_age must be a positive number of seconds, at most 86400")
    if "terminal_on_submission" in descriptor and descriptor["terminal_on_submission"] is not True:
        fail(errors, where, "async.terminal_on_submission must be true when present")
    answered = descriptor.get("answered_on_submission")
    if answered is not None and (
            not isinstance(answered, dict) or set(answered) != {"path", "in"}
            or not isinstance(answered["path"], str) or not JSON_PATH.fullmatch(answered["path"])
            or not isinstance(answered["in"], list) or not answered["in"]
            or not all(isinstance(item, str) and item for item in answered["in"])):
        fail(errors, where, "async.answered_on_submission requires exactly path (a dotted JSON "
                            "path) and in (a non-empty list of status words)")


def check_spooled_response(ep: dict, effective_async: object, where: str,
                           errors: list[str]) -> None:
    """`spooled_response: true` - a synchronous metered answer too large to buffer (inline media),
    read to disk and settled from what the row declares it reads: its usage meters
    (`settle.usage`) or, for a fixed price, its `expect` success rule. Nothing else may need the body: no
    async task, resource ownership or managed resource."""
    if ep["spooled_response"] is not True:
        fail(errors, where, "spooled_response must be true when present")
        return
    if effective_async is not None or ep.get("resource_ownership") or ep.get("managed_resource"):
        fail(errors, where, "spooled_response cannot be combined with async, resource_ownership "
                            "or managed_resource: those read the whole body")
    if not (ep.get("settle") or {}).get("usage") and not ep.get("expect"):
        fail(errors, where, "spooled_response keeps only the evidence the row declares: it needs "
                            "settle.usage or an expect success rule")


def check_resource_ownership(rule: object, where: str, input_schema: object,
                             errors: list[str]) -> None:
    """Validate declarative ownership of opaque ids. `produces` names ids a team owns on treg's shared
    provider account; `returns` names ids kept only for the end user they were given to."""
    if not isinstance(rule, dict) or not rule or set(rule) - {"requires", "produces", "returns"}:
        fail(errors, where, "resource_ownership must contain only requires, produces and/or returns")
        return
    required = rule.get("requires")
    if required is not None:
        if (not isinstance(required, dict) or set(required) - {"in", "optional"} != {"kind", "param"}
                or required.get("optional", True) is not True
                or not all(isinstance(required.get(k), str) and required[k].strip()
                           for k in ("kind", "param"))
                or required.get("in", "query") not in {"query", "body"}):
            fail(errors, where, "resource_ownership requires needs exactly kind, param, and optional in=query|body and optional: true")
        else:
            fields = _input_fields(input_schema)
            name = required["param"]
            locations = ((f"body.{name}",) if required.get("in") == "body"
                         else (f"pathParams.{name}", f"queryParams.{name}"))
            if not any(field in fields for field in locations):
                fail(errors, where, f"resource_ownership requires undeclared parameter '{name}'")
    for field, optional in (("produces", {"optional"}), ("returns", {"query"})):
        items = rule.get(field)
        if items is None:
            continue
        if not isinstance(items, list) or not items:
            fail(errors, where, f"resource_ownership.{field} must be a non-empty list")
            continue
        for item in items:
            if (not isinstance(item, dict) or set(item) - optional != {"kind", "path"}
                    or item.get("optional", True) is not True
                    or not all(isinstance(v, str) and v.strip() for k, v in item.items() if k != "optional")
                    or not PRODUCES_PATH.fullmatch(item["path"])):
                fail(errors, where, f"each resource_ownership.{field} item needs exactly kind and JSON path"
                     f", and may have {' or '.join(optional)}")


def check_result_links(rule: object, where: str, example: object, errors: list[str]) -> None:
    """`result_links: {paths, read_with}` - the answer paths of a job's direct download links to its
    result on the provider's own server, and the row that reads the same result through treg. Each
    path must hold a string in the row's example answer, read the way the call path reads it."""
    if (not isinstance(rule, dict) or set(rule) - {"read_with"} != {"paths"}
            or not isinstance(rule.get("paths"), list) or not rule["paths"]
            or not all(isinstance(path, str) and JSON_PATH.fullmatch(path) for path in rule["paths"])
            or len(set(rule["paths"])) != len(rule["paths"])
            or not isinstance(rule.get("read_with", ""), str)):
        fail(errors, where, "result_links needs paths, a non-empty list of distinct dotted JSON paths, "
                            "and may have read_with, a catalog id")
        return
    if not isinstance(example, str) or not (CATALOG / example).is_file():
        fail(errors, where, "result_links needs an example_response that shows its links")
        return
    text = (CATALOG / example).read_text()
    for path in rule["paths"]:
        if not result_links.replace(text, [path], "")[1]:
            fail(errors, where, f"result_links path '{path}' holds no text in the example answer")


def result_link_errors(cat) -> list[str]:
    """A row declaring `result_links` is a people_data row, and its `read_with` names a people_data
    row of the same provider."""
    errors = []
    for row in cat.by_id.values():
        rule = row.get("result_links")
        if not isinstance(rule, dict):
            continue
        if not row.get("people_data"):
            errors.append(f"{row['id']}: result_links is read only on a people_data row")
        target = rule.get("read_with")
        reader = cat.by_id.get(target) if target else None
        if target and (reader is None or reader["provider"] != row["provider"] or not reader.get("people_data")):
            errors.append(f"{row['id']}: result_links.read_with must name a people_data row of "
                          f"{row['provider']}, not {target}")
    return sorted(errors)


def check_managed_resource(rule: object, where: str, input_schema: object,
                           errors: list[str]) -> None:
    """Validate long-lived shared-account resource lifecycle declarations."""
    allowed = {"operation", "kind", "id", "name_from", "cleanup_endpoint", "public_lookup"}
    if not isinstance(rule, dict) or set(rule) - allowed:
        fail(errors, where, "managed_resource has unsupported fields")
        return
    operation = rule.get("operation")
    if operation not in {"create", "read", "use", "update", "delete"}:
        fail(errors, where, "managed_resource.operation must be create/read/use/update/delete")
    if not isinstance(rule.get("kind"), str) or not rule["kind"].strip():
        fail(errors, where, "managed_resource.kind must be non-empty")
    locator = rule.get("id")
    if not isinstance(locator, dict):
        fail(errors, where, "managed_resource.id must be a mapping")
        return
    if set(locator) - {"in", "name", "path", "optional", "many"}:
        fail(errors, where, "managed_resource.id has unsupported fields")
    location = locator.get("in")
    field = locator.get("name") or locator.get("path")
    if location not in {"response", "pathParams", "queryParams", "body"}:
        fail(errors, where, "managed_resource.id.in has an unsupported location")
    if not isinstance(field, str) or not field.strip():
        fail(errors, where, "managed_resource.id needs a non-empty name/path")
    elif location != "response" and f"{location}.{field}" not in _input_fields(input_schema):
        fail(errors, where, f"managed_resource id references undeclared {location}.{field}")
    for flag in ("optional", "many"):
        if flag in locator and type(locator[flag]) is not bool:
            fail(errors, where, f"managed_resource.id.{flag} must be boolean")
    if operation == "create" and location != "response":
        fail(errors, where, "managed_resource create id must come from response")
    if operation != "create" and location == "response":
        fail(errors, where, "only managed_resource create may read its id from response")
    if rule.get("cleanup_endpoint") is not None and operation != "create":
        fail(errors, where, "managed_resource.cleanup_endpoint is create-only")
    public_lookup = rule.get("public_lookup")
    if public_lookup is not None:
        if operation != "use":
            fail(errors, where, "managed_resource.public_lookup is use-only")
        if (not isinstance(public_lookup, dict)
                or set(public_lookup) != {"method", "path", "requires"}
                or public_lookup.get("method") != "GET"
                or not isinstance(public_lookup.get("path"), str)
                or public_lookup["path"].count("{id}") != 1
                or not public_lookup["path"].startswith("/")
                or not isinstance(public_lookup.get("requires"), dict)
                or not public_lookup["requires"]):
            fail(errors, where, "managed_resource.public_lookup needs GET path with {id} and requires")
        elif any(not isinstance(key, str) or not key or isinstance(value, (dict, list))
                 for key, value in public_lookup["requires"].items()):
            fail(errors, where, "managed_resource.public_lookup requires must contain scalar fields")
    name_from = rule.get("name_from")
    if name_from is not None:
        if (isinstance(name_from, dict) and set(name_from) == {"in", "path"}
                and name_from.get("in") == "response"):
            if operation != "create":
                fail(errors, where, "only managed_resource create may name a resource from its response")
            elif not isinstance(name_from.get("path"), str) or not name_from["path"].strip():
                fail(errors, where, "managed_resource.name_from needs a non-empty response path")
        elif (not isinstance(name_from, dict) or set(name_from) != {"in", "path"}
                or name_from.get("in") != "body"
                or not isinstance(name_from.get("path"), str)
                or f"body.{name_from.get('path')}" not in _input_fields(input_schema)):
            fail(errors, where, "managed_resource.name_from must reference a declared body field "
                                "or, on create, a response path")


@lru_cache(maxsize=1)
def _fx_doc(text: str) -> dict:
    return yaml.safe_load(text) or {}


def _credit_rate(provider: str | None) -> object:
    """The provider credit rate fx.yaml declares."""
    fx = _fx_doc((CATALOG / "fx.yaml").read_text())
    entry = (fx.get("credit_rates_usd") or {}).get(provider or "")
    return entry.get("usd") if isinstance(entry, dict) else entry


def _unit_rate(provider: str | None, unit: object) -> object:
    """The provider-scoped native-meter rate fx.yaml declares."""
    fx = _fx_doc((CATALOG / "fx.yaml").read_text())
    entry = ((fx.get("unit_rates_usd") or {}).get(provider or "") or {}).get(str(unit or ""))
    return entry.get("usd") if isinstance(entry, dict) else entry


_CEILING_PARAM_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def check_ceiling_param(rule, where: str, errors: list[str], *, prefix: str,
                        cost: dict | None = None, input_schema: object = None) -> None:
    """A call's ceiling forwarded upstream. A file header declares the caller's ceiling as a USD
    query pair and nothing else. A row (`cost`) may also place it in the JSON body, state it in the
    provider's credits and fill it with the call's hold (`value: hold`).

    `in: header` is refused so a declaration the relay cannot honour is not silently ignored.
    """
    row = cost is not None
    shape = "{in: query | body, name: <identifier>, unit: usd | credit, value: hold?}" if row \
        else "{in: query, name: <identifier>, unit: usd}"
    if (not isinstance(rule, dict) or not {"in", "name", "unit"} <= set(rule) <= {"in", "name", "unit", "value"}
            or rule.get("in") not in (("query", "body") if row else ("query",))
            or rule.get("unit") not in (("usd", "credit") if row else ("usd",))
            or ("value" in rule and (not row or rule["value"] != "hold"))
            or not isinstance(rule.get("name"), str)
            or not _CEILING_PARAM_NAME.fullmatch(rule["name"])):
        fail(errors, where, f"{prefix} must be {shape}")
        return
    if rule["unit"] == "credit" and cost.get("currency") != "credit":
        fail(errors, where, f"{prefix} unit credit needs a cost priced in credits")
    if rule["in"] == "body":
        spec = input_schema if isinstance(input_schema, dict) else {}
        body = spec.get("body") if isinstance(spec.get("body"), dict) else {}
        if spec.get("bodyType") != "json" or rule["name"] not in body:
            fail(errors, where, f"{prefix} in: body needs a JSON body that declares {rule['name']}")


_CLIENT_HEADER_NAME = re.compile(r"x-[a-z0-9]+(?:-[a-z0-9]+)*")


def check_client_header(name, where: str, errors: list[str], key: str = "client_header") -> None:
    """A header treg fills on its own key (`client_header`, `partner_header`): a lower-case `x-`
    name that cannot collide with treg's own headers or a credential."""
    if (not isinstance(name, str) or not _CLIENT_HEADER_NAME.fullmatch(name)
            or name.startswith("x-treg-") or name in {"x-api-key", "x-forwarded-for", "x-real-ip"}):
        fail(errors, where, f"{key} must be a lower-case x- header name, not x-treg-* or a credential header")


def check_provider_query_params(block, where: str, errors: list[str]) -> None:
    """A file-header `queryParams` block: optional query parameters every endpoint of the provider
    accepts, merged by the loader into each endpoint's own `input.queryParams`.

    A shared parameter cannot be required: it would silently make every row's request invalid.
    """
    if not isinstance(block, dict) or not block:
        fail(errors, where, "queryParams must be a non-empty mapping of parameter name to spec")
        return
    for pname, spec in block.items():
        if not isinstance(pname, str) or not _CEILING_PARAM_NAME.fullmatch(pname) or not isinstance(spec, dict):
            fail(errors, where, f"queryParams.{pname} must be an identifier mapped to a field spec")
        elif spec.get("required"):
            fail(errors, where, f"queryParams.{pname}: a provider-level query parameter cannot be required")
        else:
            for message in params.declaration_errors(spec, f"queryParams.{pname}"):
                fail(errors, where, message)
    # a query parameter is never a body property, so no `formerly` here can give a body hint
    check_formerly({"input": {"queryParams": block}}, where, errors)


def check_fresh(day: dt.date, key: str, where: str, warnings: list[str]) -> None:
    if (age := (dt.date.today() - day).days) > STALE_DAYS:
        warnings.append(f"{where}: {key} is {age} days old (> {STALE_DAYS}) — re-check the price")


SHARED_PLAN_KIND = "treg_shared_plan"
TRIAL_KIND = "treg_trial"


def check_fx(errors: list[str]) -> None:
    """The fx entries that carry a rate TREG SET, not one the vendor published.

    A `kind: treg_shared_plan` entry is the catalog asserting its own price for a flat-fee provider.
    Everything downstream shows the basis string as
    provenance, so the honesty lives in that string — these checks make it impossible to add a
    treg-set rate that does not say whose price it is, what the vendor fee was, and what volume it
    breaks even at. A treg rate card with none of that printed is exactly the dishonesty the design
    exists to avoid.
    """
    fx = _fx_doc((CATALOG / "fx.yaml").read_text())
    for service, entry in (fx.get("credit_rates_usd") or {}).items():
        if not isinstance(entry, dict):
            continue
        where = f"fx.yaml credit_rates_usd.{service}"
        kind = entry.get("kind")
        basis = str(entry.get("basis") or "")
        if kind is None:
            # a vendor-published rate; but prose claiming a treg rate without the marker is drift
            # between what the machine knows and what the human reads
            if "treg shared-plan" in basis.lower():
                fail(errors, where, "basis claims a treg shared-plan rate but has no "
                                    f"`kind: {SHARED_PLAN_KIND}` marker")
            continue
        if kind == TRIAL_KIND:
            # A ZERO rate treg set: served on treg's own free-tier key as a capped taste. The
            # allowance is what makes $0 honest — without it the zero reads as unlimited and the
            # shared free key dies to the first looping agent.
            if entry.get("usd") not in (0, 0.0):
                fail(errors, where, "a treg_trial rate must be exactly 0 — a non-zero treg-set "
                                    "price is a shared plan, not a trial")
            allowance = entry.get("trial_calls_per_team_day")
            if not isinstance(allowance, int) or allowance <= 0:
                fail(errors, where, "trial_calls_per_team_day (a positive integer) is required — "
                                    "at $0 the allowance is the only congestion control")
            if not basis.startswith("treg trial rate"):
                fail(errors, where, "basis must START with 'treg trial rate' so every surface "
                                    "showing provenance says whose $0 this is")
            if not entry.get("source") or not entry.get("checked"):
                fail(errors, where, "source and checked are required on a treg-set rate")
            continue
        if kind != SHARED_PLAN_KIND:
            fail(errors, where, f"unknown kind {kind!r} (only {SHARED_PLAN_KIND!r} and "
                                f"{TRIAL_KIND!r} exist)")
            continue
        if not isinstance(entry.get("usd"), (int, float)) or entry["usd"] <= 0:
            fail(errors, where, "a treg_shared_plan rate must carry a positive usd — null means "
                                "'unpriced', which needs no marker")
        if not basis.startswith("treg shared-plan rate"):
            fail(errors, where, "basis must START with 'treg shared-plan rate' so every surface "
                                "showing provenance says whose price this is")
        if not re.search(r"\$[\d,]+(?:\.\d+)?\s*/\s*(?:mo|yr)", basis):
            fail(errors, where, "basis must name the vendor fee (e.g. '$49.99/mo')")
        if not re.search(r"break-even at [\d,]+ calls/mo", basis):
            fail(errors, where, "basis must state 'break-even at N calls/mo'")
        if not entry.get("source") or not entry.get("checked"):
            fail(errors, where, "source and checked are required on a treg-set rate")
        fee = entry.get("fee_usd_month")
        if not isinstance(fee, (int, float)) or fee <= 0:
            fail(errors, where, "fee_usd_month is required on a treg_shared_plan entry — the "
                                "recovery report computes fee vs collected from it, and a fee that "
                                "lives only in prose cannot be computed against")


_ALIAS_KEY = re.compile(r"^[a-z0-9\u3400-\u9fff]+$")
_ALIAS_TARGET = re.compile(r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*|[\u3400-\u9fff]+)$")


def check_aliases(errors: list[str], warnings: list[str]) -> None:
    """aliases.yaml — the query-side vocabulary map (catalog_store.search).

    Keys must survive query tokenization as one token. Targets may also be a lowercase hyphenated
    phrase: matching uses the target string directly against catalog text, which is exactly what
    lets compact queries such as t2v bridge to the selective phrase text-to-video. A target that
    occurs nowhere in catalog text is dead weight and produces a warning."""
    path = CATALOG / "aliases.yaml"
    if not path.exists():
        return
    doc = yaml.safe_load(path.read_text()) or {}
    corpus = "\n".join(p.read_text().lower() for p in CATALOG.glob("*.yaml") if p != path)
    for key, vals in (doc.get("aliases") or {}).items():
        where = f"aliases.yaml {key}"
        if not _ALIAS_KEY.fullmatch(str(key)):
            fail(errors, where, "key must be one lowercase word (it must survive the tokenizer)")
        if not isinstance(vals, list) or not vals:
            fail(errors, where, "value must be a non-empty list of words")
            continue
        for v in vals:
            if not _ALIAS_TARGET.fullmatch(str(v)):
                fail(errors, where, f"alias {v!r} must be one lowercase word or hyphenated phrase")
            elif str(v) == str(key):
                fail(errors, where, "alias points at itself")
            elif str(v) not in corpus:
                warnings.append(f"{where}: alias {v!r} occurs nowhere in the catalog — dead weight")


def check_ids(rows: dict[str, dict], aliases: dict[str, str], errors: list[str]) -> None:
    """An alias is its own name for one tool of the same provider, and no tool's id carries the old
    `.x.` tier marker: the second segment `x` is the platform X."""
    for alias, endpoint_id in aliases.items():
        where = f"id_aliases.yaml {alias}"
        if alias in rows:
            fail(errors, where, "is already a tool's id")
        if endpoint_id not in rows:
            fail(errors, where, f"names no tool: {endpoint_id}")
        if store.provider_for_id(alias) != store.provider_for_id(endpoint_id):
            fail(errors, where, f"names another provider's tool: {endpoint_id}")
        if ":" in alias:
            fail(errors, where, "must not contain ':', which starts a call variant")
    prefixes = {service: prefix for prefix, service in store.PROVIDER_BY_PREFIX.items()}
    for eid, row in rows.items():
        provider = row.get("provider")
        prefix = prefixes.get(provider, provider)
        if provider and (not eid.startswith(f"{prefix}.") or store.provider_for_id(eid) != provider):
            fail(errors, eid, f"id must start with '{prefix}.' for provider '{provider}'")
        capability = str(row.get("capability") or "")
        names_x = capability.startswith("x.") and eid.partition(".")[2].startswith(capability)
        if eid.split(".")[1:2] == ["x"] and not names_x:
            fail(errors, eid, "ids carry no `.x.` tier marker; write "
                              f"'{eid.replace('.x.', '.', 1)}'")


def _description_key(description: object) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(description or "").lower()).split())


PEOPLE_INPUT_WORDS = ("email", "phone", "mobile", "linkedin", "firstname", "lastname", "fullname", "profileurl")


def _people_input_names(input_schema: object) -> list[str]:
    if not isinstance(input_schema, dict):
        return []
    names: list[str] = []
    for location in ("queryParams", "pathParams", "body"):
        specs = input_schema.get(location)
        if location == "body" and isinstance(specs, dict) and isinstance(specs.get("properties"), dict):
            specs = specs["properties"]
        for name in specs if isinstance(specs, dict) else ():
            if any(w in str(name).lower().replace("-", "").replace("_", "") for w in PEOPLE_INPUT_WORDS):
                names.append(str(name))
    return names


PEOPLE_PLATFORMS = ("people", "linkedin")


def _people_data_trigger(row: dict) -> str | None:
    if names := _people_input_names(row.get("input")):
        return f"takes {names[0]}"
    if row.get("platform") in PEOPLE_PLATFORMS:
        return f"platform {row['platform']}"
    return None


def people_data_errors(row: dict) -> list[str]:
    """`row` is a loaded catalog row: `people_data_set` and `platform` are the store's resolved values."""
    if row.get("people_data_set") or (trigger := _people_data_trigger(row)) is None:
        return []
    return [f"{row.get('id')}: {trigger}; set people_data: true or false on the row or its capability"]


def _field_key(name: object) -> str:
    return str(name).lower().replace("-", "").replace("_", "")


_PROFILE_URL = re.compile(r"linkedin\.com/in/[^/?#\s\"']+", re.IGNORECASE)
_CONTACT_KEY_WORDS = ("email", "phone", "mobile", "linkedin")
PERSON_LIST_KEYS = frozenset({"people", "persons", "contacts", "employees", "leads", "prospects", "candidates",
                              "founders", "executives", "decisionmakers"})

# Rows whose example answer shows a person but that are not labelled people_data, each reviewed.
ANSWER_PEOPLE_EXCEPTIONS = {
    "hunter.account.usage": "the caller's own account holder, not a third party",
    "scrapecreators.v1-google-search": "a web search: a result may link a LinkedIn profile, the tool looks up no person",
    "apify.capterra.product.reviews": "software reviews: the reviewer object's verifiedLinkedIn is a yes/no badge, not a contact",
}


def _names_person(obj: dict) -> bool:
    keys = {_field_key(k) for k in obj}
    return "fullname" in keys or "personname" in keys or {"firstname", "lastname"} <= keys


def answer_person_sign(doc: object) -> str | None:
    """What in an answer shows that it returns a real person, or None: a LinkedIn profile URL, an
    object with a person's name beside a contact field, or a list of named people under a people key."""
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if _PROFILE_URL.search(node):
                return "a LinkedIn profile URL"
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if _names_person(node) and any(w in _field_key(k) for k in node for w in _CONTACT_KEY_WORDS):
                return "a person's name beside a contact field"
            for k, v in node.items():
                if (_field_key(k) in PERSON_LIST_KEYS and isinstance(v, list)
                        and any(isinstance(i, dict) and _names_person(i) for i in v)):
                    return f"a list of named people under {k!r}"
            stack.extend(node.values())
    return None


def _example_answers(row: dict) -> list[object]:
    out = []
    for name in dict.fromkeys(n for n in (row.get("example_file"), row.get("terminal_example_file")) if n):
        try:
            out.append(json.loads((CATALOG / store.EXAMPLES_DIRNAME / name).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def _answer_sign(row: dict) -> str | None:
    return next((sign for doc in _example_answers(row) if (sign := answer_person_sign(doc))), None)


def people_answer_errors(row: dict) -> list[str]:
    """A loaded row not labelled people_data whose example answer returns a person."""
    if row.get("people_data") or str(row.get("id")) in ANSWER_PEOPLE_EXCEPTIONS:
        return []
    if (sign := _answer_sign(row)) is None:
        return []
    return [f"{row.get('id')}: its example answer holds {sign}; set people_data: true, or add the row to "
            "ANSWER_PEOPLE_EXCEPTIONS with a reason"]


def finished_job_errors(row: dict, by_id: dict) -> list[str]:
    """An async row whose `expect` refuses its job's poll answer: every finished job would settle
    at 0. A `reported` settle is read off the submission, before `expect`."""
    if not (row.get("async") and row.get("expect") and "bill" in row) or "reported" in (row.get("settle") or {}):
        return []
    poll = by_id.get((row["async"].get("poll") or {}).get("endpoint")) or {}
    answers = _example_answers({"example_file": row.get("terminal_example_file") or poll.get("example_file")})
    if not answers:
        return [f"{row['id']}: its expect also judges the finished job; declare terminal_example_response"]
    refused = outcome.expect_failure(row, answers[0])
    return [] if refused is None else [
        f"{row['id']}: its expect refuses the finished job ({refused}), which would settle at 0; "
        "accept both answers with `any`"]


def stale_answer_exceptions(cat) -> list[str]:
    return [f"ANSWER_PEOPLE_EXCEPTIONS {eid}: no longer needed (not in the catalog, labelled, or no person "
            "in its example answer); remove it"
            for eid in sorted(ANSWER_PEOPLE_EXCEPTIONS)
            if (row := cat.by_id.get(eid)) is None or row.get("people_data") or _answer_sign(row) is None]


_SLUG_NOTE = re.compile(r"(?<![\w-])(?:slug|public[ _-]?identifier|username|user name|handle|vanity|shorthand)"
                        r"(?![\w-])", re.IGNORECASE)
_OTHER_NOTE = re.compile(r"compan(?:y|ies)|employer|organi[sz]ation|school|/company/|article|post|pulse|"
                         r"newsletter|job|group|event", re.IGNORECASE)
_PERSON_NOTE = re.compile(r"profile|person|people|member|/in/", re.IGNORECASE)


def takes_bare_linkedin(spec: dict) -> bool:
    """Whether a parameter's own words say it takes a person's bare LinkedIn slug, public identifier,
    username or handle (not a company's, a post's or another object's)."""
    text = f"{spec.get('note') or ''} {spec.get('description') or ''}"
    return ("linkedin" in text.lower() and bool(_SLUG_NOTE.search(text))
            and not (_OTHER_NOTE.search(text) and not _PERSON_NOTE.search(text)))


def input_params(inp: object):
    """(location, key path, spec) of every declared request parameter, nested body members by their
    path; an array's items add no segment."""
    if not isinstance(inp, dict):
        return
    blocks = (("query", inp.get("queryParams")), ("path", inp.get("pathParams")),
              ("body", params.body_fields(inp.get("body"))[0]))
    stack = [(where, spec, (str(name),)) for where, block in blocks if isinstance(block, dict)
             for name, spec in block.items()]
    while stack:
        where, spec, path = stack.pop()
        if not isinstance(spec, dict):
            continue
        yield where, path, spec
        if isinstance(props := spec.get("properties"), dict):
            stack.extend((where, child, (*path, str(name))) for name, child in props.items())
        if isinstance(spec.get("items"), dict):
            stack.append((where, spec["items"], path))


def linkedin_mark_errors(row: dict) -> list[str]:
    """A parameter that says it takes a bare LinkedIn slug, on a row the opt-out check does not read
    it on: not a LinkedIn tool, no `linkedin` in its name, not `linkedin: true` (on it or a member)
    and not filled from a LinkedIn identity by the row's routing adapter."""
    from treg.application.call import suppression as call_suppression

    if str(row.get("platform") or "").lower() == "linkedin":
        return []
    declared = list(input_params(row.get("input")))
    marked = {_field_key(".".join(path)) for _, path, spec in declared if spec.get("linkedin") is True}
    fields = None
    errors = []
    for _, path, spec in declared:
        key = _field_key(".".join(path))
        if not takes_bare_linkedin(spec) or any("linkedin" in _field_key(p) for p in path):
            continue
        fields = marked | call_suppression.slug_fields(row) if fields is None else fields
        if key in fields or any(f.startswith(key + ".") for f in fields):
            continue
        errors.append(f"{row.get('id')}: parameter {'.'.join(path)} takes a bare LinkedIn profile slug; "
                      "mark it linkedin: true")
    return errors


def routed_people_data_errors(cat) -> list[str]:
    from treg.domain.catalog.routing.synthetic import ROUTED_PROVIDER

    errors = []
    for row in cat.endpoints:
        if row["provider"] != ROUTED_PROVIDER or row["capability"] in cat.capability_people_data:
            continue
        kids = [e for e in cat.for_capability(row["capability"]) if e["provider"] != ROUTED_PROVIDER]
        if any(_people_data_trigger(e) or e.get("people_data_set") for e in kids):
            errors.append(f"{row['id']}: routed capability {row['capability']} has no capability_people_data decision")
    return errors


def people_job_errors(cat) -> list[str]:
    """An async people_data row's poll and result rows read the same person's result, so they are
    people_data too; and a people_data row is never relayed from disk (`spooled_response`), where its
    answer cannot be checked against the people opt-out list."""
    errors = []
    for row in cat.by_id.values():
        if not row.get("people_data"):
            continue
        if row.get("spooled_response"):
            errors.append(f"{row['id']}: a people_data row cannot declare spooled_response")
        descriptor = row.get("async") or {}
        for role, target in (("poll", (descriptor.get("poll") or {}).get("endpoint")),
                             ("result fetch", (descriptor.get("result") or {}).get("fetch"))):
            reader = cat.by_id.get(target) if target else None
            if reader is not None and not reader.get("people_data"):
                errors.append(f"{target}: the {role} row of people_data row {row['id']} must be "
                              "people_data: true")
    return sorted(set(errors))


def check_proposed_capabilities(taxonomy: dict[str, str], docs: list[tuple[str, dict]],
                                errors: list[str], warnings: list[str]) -> None:
    """Keep `proposed_capabilities` a staging area, not a second taxonomy.

    The loader merges every proposal into the live taxonomy (first file wins the description), so
    an unmerged proposal is fully live: a duplicate of a taxonomy id is dead text, two descriptions
    for one id means the page title depends on filename order, and a proposal two providers already
    use is a shared join key that belongs in capabilities.yaml. Two ids of one platform with the
    same description are one job under two names, which splits its comparison row in two."""
    proposals: dict[str, dict[str, str]] = {}
    users: dict[str, set[str]] = {}
    for name, data in docs:
        provider = str(data.get("provider") or "")
        for cap, desc in (data.get("proposed_capabilities") or {}).items():
            proposals.setdefault(cap, {})[name] = desc
        for ep in data.get("endpoints") or []:
            if isinstance(ep, dict) and ep.get("capability"):
                users.setdefault(ep["capability"], set()).add(provider)
    for cap, by_file in sorted(proposals.items()):
        where = f"proposed_capabilities {cap}"
        if cap in taxonomy:
            fail(errors, where, f"already in capabilities.yaml; delete the proposal from {sorted(by_file)}")
            continue
        if len({_description_key(d) for d in by_file.values()}) > 1:
            fail(errors, where, f"proposed with different descriptions in {sorted(by_file)}; "
                                "agree on one (or promote it to capabilities.yaml)")
        if len(users.get(cap, ())) >= 2:
            warnings.append(f"{where}: used by {sorted(users[cap])}; promote it to capabilities.yaml")
        if cap.split(".")[0] == "people" and any(
                cap not in (data.get("proposed_people_data") or {}) for name, data in docs if name in by_file):
            fail(errors, where, "set people_data on it in proposed_people_data")
    same: dict[tuple[str, str], set[str]] = {}
    described = [(cap, desc) for cap, desc in taxonomy.items()]
    described += [(cap, desc) for cap, by_file in proposals.items() if cap not in taxonomy
                  for desc in by_file.values()]
    for cap, desc in described:
        key = _description_key(desc)
        if key:
            same.setdefault((cap.split(".")[0], key), set()).add(cap)
    for (_, desc), caps in sorted(same.items()):
        if len(caps) > 1:
            warnings.append(f"capabilities {sorted(caps)} share the description {desc!r}; "
                            "unify them on one id or tell the jobs apart")


PLUGIN_TESTS = ROOT / "tests" / "plugins"


def check_row(ep: dict, provider: str, tier: str, adapters: dict, where: str,
                 errors: list[str]) -> None:
    """A core row is priced, its miss lives on the row (its adapter only maps fields), its
    plugins import from its own provider's module, each function has a unit test
    (`tests/plugins/test_<module>.py` names it), and a plugin that reads an answer has an example
    response to read."""
    if tier == "core" and ep.get("price") is None:
        fail(errors, where, "a core row needs a price")
    if ep.get("ceiling_param") is not None:
        rule = {k: v for k, v in ep["ceiling_param"].items() if v is not None}
        check_ceiling_param(rule, where, errors, prefix="ceiling_param",
                            cost=ep.get("price") or {}, input_schema=ep.get("input"))
    if (adapters.get(ep.get("id")) or {}).get("miss"):
        fail(errors, where, "a row's miss is its own `miss` rule: remove the adapter's miss "
                            "from adapters.yaml")
    names = [ep[k][word] for k in ("reserve", "settle", "error", "miss", "platform_check")
             for word in ("plugin", "ok_plugin") if isinstance(ep.get(k), dict) and ep[k].get(word)]
    for name in names:
        try:
            plugins.resolve(name, provider)
        except ValueError as exc:
            fail(errors, where, str(exc))
            continue
        module, _, function = name.partition(".")
        test = PLUGIN_TESTS / f"test_{module}.py"
        if not test.is_file() or function not in test.read_text(encoding="utf-8"):
            fail(errors, where, f"plugin {name} has no unit test in tests/plugins/test_{module}.py")
    asks = {(ep.get(k) or {}).get("plugin") for k in ("reserve", "platform_check")}
    judges = any(name not in asks for name in names)
    if judges and not (ep.get("example_response") and (CATALOG / str(ep["example_response"])).is_file()):
        fail(errors, where, "a row that names a plugin needs an example_response")


def _rated(provider: str, currency: str, unit: object = None, *, unknown: bool = False) -> bool:
    """A money unit resolves to a USD rate: usd itself, the provider's credit, its meter `unit`,
    or a currency's fx rate. With `unknown`, a credit or meter rate declared `usd: null` (no
    published price, so the row stays native and treg's key never serves it) also counts."""
    if currency in ("usd", "USD"):
        return True
    fx = _fx_doc((CATALOG / "fx.yaml").read_text())
    if currency in ("credit", "unit"):
        entries = (fx.get("credit_rates_usd") if currency == "credit"
                   else (fx.get("unit_rates_usd") or {}).get(provider)) or {}
        key = provider if currency == "credit" else str(unit or "")
        rate = _credit_rate(provider) if currency == "credit" else _unit_rate(provider, unit)
        return _finite_number(rate) or (unknown and key in entries and rate is None)
    return _finite_number((fx.get("rates_to_usd") or {}).get(currency))


def _field(path: str, input_schema: object) -> str:
    """A request path (`body.x`, `query.x`) as the declared input field it names."""
    return served_location(path, input_schema if isinstance(input_schema, dict) else {})


def check_price(row: schema.V2Row, ep: dict, provider: str, where: str, errors: list[str],
                  *, async_default: object = None) -> None:
    """What the strict model cannot see alone: every money unit resolves to a rate, and every
    request path a price or a hold reads names a declared input field of the right kind."""
    inp = ep.get("input") or {}
    fields = _input_fields(inp)
    price, settle, reserve = row.price, row.settle, row.reserve
    if price is not None and not _rated(provider, price.currency, price.unit, unknown=True):
        fail(errors, where, f"price.currency {price.currency}"
                            f"{f' (unit {price.unit})' if price.currency == 'unit' else ''} has no "
                            f"fx.yaml rate for '{provider}'")
    if price is not None and price.rates is not None and (price.display is None or price.display.value is None):
        fail(errors, where, "price.rates needs display: {unit, value}, the most one item costs; "
                            "without it the hold (reserve.max) shows as the unit price")
    for name, rule in (("settle.reported", settle and settle.reported), ("settle.usage", settle and settle.usage)):
        if rule is not None and not _rated(provider, rule.unit if rule.unit in ("usd", "credit") else "unit",
                                              rule.unit):
            fail(errors, where, f"{name}.unit '{rule.unit}' is not usd, credit or an fx.yaml "
                                f"unit_rates_usd meter of '{provider}'")
    asynchronous = row.async_ is not None
    if asynchronous and settle and settle.reported and settle.reported.header:
        fail(errors, where, "async submission billing cannot read settle.reported.header")
    if settle is not None and settle.reported is not None and _price_is_free(ep.get("price")):
        fail(errors, where, "a free price never settles from a reported charge: opt out of the "
                            "provider's settle with `settle: null`")
    if settle is not None and settle.worst_case is not None and price is not None:
        bound = price.value if price.value is not None else (price.fallback.value if price.fallback else None)
        if bound is not None and settle.worst_case < bound:
            fail(errors, where, f"settle.worst_case {settle.worst_case} is below the hold it raises ({bound})")
    if settle is not None and settle.usage is not None and settle.usage.terms and settle.usage.unit != "usd":
        fail(errors, where, "settle.usage.terms rates are USD per unit; its unit must be usd")
    if reserve is not None and reserve.rows is not None:
        spec = fields.get(_field(reserve.rows.param, inp))
        if spec is None or spec.get("type") != "integer":
            fail(errors, where, f"reserve.rows.param '{reserve.rows.param}' must name a declared integer input field")
    if reserve is not None and reserve.entities is not None:
        sources = reserve.entities.from_ if isinstance(reserve.entities.from_, list) else [reserve.entities.from_]
        for path in sources:
            if not parse_path(path).many and fields.get(_field(path, inp)) is None:
                fail(errors, where, f"reserve.entities.from '{path}' must name a declared input field")
    if reserve is not None and reserve.money is not None:
        spec = fields.get(_field(reserve.money.param, inp))
        if spec is None or spec.get("type") not in ("number", "string"):
            fail(errors, where, f"reserve.money.param '{reserve.money.param}' must name a declared "
                                "number or string input field")
        if price is None:
            fail(errors, where, "reserve.money needs a price beside it")
    if price is None or price.table is None:
        return
    assert price.fallback is not None
    if not price.fallback.note.strip():
        fail(errors, where, "price.fallback.note must explain the explicit upper bound")
    equalities = all(isinstance(c, Leaf) and c.op == "equals" for entry in price.table for c in entry.when)
    prior_conditions: list[dict] = []
    for index, entry in enumerate(price.table):
        rwhere = f"{where}:price.table[{index}]"
        if equalities:
            when = {_field(leaf.path, inp): leaf.value for leaf in leaves(entry.when)}
            _check_table_when(when, fields, prior_conditions, rwhere, errors)
        else:
            for leaf in leaves(entry.when):
                if _field(leaf.path, inp) not in fields:
                    fail(errors, rwhere, f"'{leaf.path}' is not a declared input field")
        multiplier = entry.model_dump(include={"times", "times_min"}, exclude_none=True)
        if entry.times is not None:
            multiplier["times"] = _field(entry.times, inp)
        upper = _table_upper(multiplier, fields, rwhere, errors)
        if upper is None:
            continue
        maximum = entry.value if entry.times is None else entry.value * Decimal(str(upper))
        if price.fallback.value < maximum:
            fail(errors, rwhere, "price.fallback.value must be at least every table row's maximum "
                                f"computable price ({price.fallback.value} < {maximum})")


def check_routing(errors: list[str], endpoints: dict[str, dict] | None = None,
                  warnings: list[str] | None = None) -> None:
    """contracts.yaml and adapters.yaml parse whole, every expression in them included, and an
    adapter's `soft:` names its contract's keys."""
    from treg.domain.catalog.routing.contracts import (parse_adapters, parse_contracts, retired_contract_keys,
                                                        soft_problems, soft_unrouted)

    parsed = {}
    for name, parse in (("contracts.yaml", parse_contracts), ("adapters.yaml", parse_adapters)):
        try:
            doc = schema.read_yaml(CATALOG / name) or {}
            parsed[name] = parse(doc)
        except (ValueError, TypeError, AttributeError) as exc:
            fail(errors, name, f"does not parse: {exc}")
            continue
        if name == "contracts.yaml":
            # The loader skips a retired key so an older catalog still loads; the shipped one may not carry it.
            for problem in retired_contract_keys(doc):
                fail(errors, name, problem)
    if len(parsed) == 2:
        capability_of = {eid: str(ep.get("capability") or "") for eid, ep in (endpoints or {}).items()}
        for problem in soft_problems(parsed["adapters.yaml"], parsed["contracts.yaml"], capability_of):
            fail(errors, "adapters.yaml", problem)
        if warnings is not None:
            warnings += soft_unrouted(parsed["adapters.yaml"], parsed["contracts.yaml"], endpoints or {})
    path = CATALOG / "contracts.yaml"
    for cap, contract in (((schema.read_yaml(path) or {}) if path.is_file() else {}).get("contracts") or {}).items():
        if not isinstance(contract, dict):
            continue
        fields = [(f"identity.{k}", v) for variant in contract.get("identity") or [] if isinstance(variant, dict)
                  for k, v in variant.items()]
        fields += [(f"{section}.{k}", v) for section in ("filters", "output")
                   for k, v in (contract.get(section) or {}).items()]
        fields += [(f"row.{k}", v) for k, v in ((contract.get("row") or {}).get("fields") or {}).items()]
        for at, value in fields:
            spec = value if isinstance(value, dict) else {"type": value}
            spec = {k: v for k, v in spec.items() if k not in ("analytics", "required", "note", "default")}
            for message in params.declaration_errors(spec, at):
                fail(errors, f"contracts.yaml:{cap}", message)


_UNIT_PRICE_KEYS = ("base", "per", "round")   # `price.rates` has no unit price to apply them to
_RESTATED = {"price": (schema.v2.Price, ("currency", "unit", *_UNIT_PRICE_KEYS)),
             "bill": (schema.v2.Bill, ("miss", "error", "free_when"))}


def check_derived_platform(ep: dict, where: str, errors: list[str]) -> None:
    if ep.get("capability") and "platform" in ep:
        fail(errors, where, "remove platform: it is the first segment of the row's capability")


def check_partial_override(ep: dict, defaults: dict | None, where: str, errors: list[str]) -> None:
    """A row's own `price` or `bill` replaces the provider's default whole, so a default subkey it
    leaves out would change the charge unsaid. Free rows and `null` opt-outs have none to lose."""
    for key, (model, subkeys) in _RESTATED.items():
        default, own = (defaults or {}).get(key), ep.get(key)
        if not isinstance(default, dict) or not isinstance(own, dict) or str(own.get("value")) == "0":
            continue
        for sub in subkeys:
            if (sub in default and sub not in own and default[sub] != model.model_fields[sub].default
                    and not ("rates" in own and sub in _UNIT_PRICE_KEYS)):
                fail(errors, where, f"{key} replaces the provider's default whole and drops its "
                                    f"{sub}: {default[sub]}; write {sub} on the row")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Validate the endpoint catalog.")
    parser.add_argument("services", nargs="*", help="only these providers (both tiers)")
    parser.add_argument("--base", metavar="REF",
                        help="judge the text of rows added or changed against REF")
    args = parser.parse_args(argv)
    warnings: list[str] = []
    errors: list[str] = []
    changed = changed_since(args.base) if args.base else set()
    reflect = reflect_entries()
    check_fx(errors)
    check_aliases(errors, warnings)
    tax = schema.read_yaml(CATALOG / "capabilities.yaml")
    platforms = set(tax.get("platforms") or {})
    taxonomy = tax.get("capabilities") or {}
    capabilities = set(taxonomy)

    from treg.oauth_providers import REGISTRY

    only = set(args.services)
    all_files = sorted(p for p in CATALOG.glob("*.yaml")
                       if p.name not in ("capabilities.yaml", "fx.yaml", "aliases.yaml", "contracts.yaml", "adapters.yaml",
                                         "id_aliases.yaml"))
    # Successors can appear later in the same file or in another provider. Build the reference map
    # before validating any row; a one-pass lookup would make validity depend on filename order.
    # Every file and row goes through the strict models the loader uses (catalog schema v2); the
    # checks below judge only what parsed.
    hits: set[tuple[str, str]] = set()
    parsed: dict[Path, schema.EndpointDoc] = {}
    for path in all_files:
        try:
            parsed[path] = schema.read_endpoint_file(path, hits)
        except schema.CatalogSchemaError as exc:
            errors.append(str(exc))
    try:
        defaults = schema.provider_defaults(parsed.values())
    except schema.CatalogSchemaError as exc:
        errors.append(str(exc))
        defaults = {}
    endpoint_status: dict[str, str] = {}
    endpoint_index: dict[str, dict] = {}
    docs: list[tuple[str, dict]] = []
    for path, doc in parsed.items():
        docs.append((path.name, doc.raw))
        for ep in doc.raw["endpoints"]:
            if isinstance(ep, dict) and ep.get("id"):
                endpoint_id = str(ep["id"])
                endpoint_status[endpoint_id] = str(ep.get("status") or "").strip()
                endpoint_index[endpoint_id] = {**schema.merge(ep, defaults.get(doc.provider)),
                                               "provider": doc.provider}
    check_proposed_capabilities(taxonomy, docs, errors, warnings)
    id_aliases = CATALOG / "id_aliases.yaml"
    check_ids(endpoint_index, (schema.read_yaml(id_aliases) or {}).get("aliases") or {}
              if id_aliases.is_file() else {}, errors)
    try:
        loaded = store.load(directory=CATALOG)
    except (ValueError, schema.CatalogSchemaError) as exc:
        loaded = None
        errors.append(f"people_data checks skipped, the catalog does not load: {exc}")
    adapter_rows = ((schema.read_yaml(CATALOG / "adapters.yaml") or {}).get("adapters") or {}
                    if (CATALOG / "adapters.yaml").is_file() else {})
    files = [p for p in all_files if p in parsed]
    uses: list[violations.Use] = []
    # "tikhub" selects tikhub.yaml AND tikhub.extended.yaml — a service is both its tiers
    service_of = {p: p.stem.removesuffix(".extended") for p in files}
    if only:
        files = [p for p in files if service_of[p] in only]
        missing = only - {service_of[p] for p in files}
        for m in missing:
            fail(errors, m, "no such catalog file")

    seen_ids: dict[str, str] = {}
    # (service, method, path) -> {tier: [ids]} — to catch the same operation shipping in BOTH tiers.
    # Some providers multiplex one URL across many jobs (SerpApi's `engine`, BrightData's
    # `dataset_id`, GAQL's query body), so a core/extended path collision is legitimate THERE and
    # only there. Everywhere else it is an ingest-dedup failure.
    # Some APIs deliberately expose several catalog jobs on one method/path and select the job by
    # required parameters. Instagram Graph's profile read and business_discovery both call
    # GET /{ig_user_id}; the latter is selected by its required business_discovery `fields` value.
    PARAM_MULTIPLEXED = {"serpapi", "searchapi", "brightdata", "google-ads", "instagram", "minimax", "openrouter"}
    route_tiers: dict[tuple, dict[str, list[str]]] = {}
    for path in files:
        name = path.name
        text = path.read_text()
        data = parsed[path].raw
        extended_file = parsed[path].tier == "extended"
        service = parsed[path].provider
        if service not in REGISTRY:
            fail(errors, name, f"provider '{service}' not in oauth_providers.REGISTRY")
        src = data.get("source")
        # core files cite the docs they were curated from; extended files cite the specs they were
        # generated from, so that a re-run is reproducible from the file alone
        need = "spec_urls" if extended_file else "docs"
        if not isinstance(src, dict) or not src.get(need):
            fail(errors, name, f"source.{need} missing")
        if "ceiling_param" in data:
            check_ceiling_param(data.get("ceiling_param"), name, errors, prefix="ceiling_param")
        if "queryParams" in data:
            check_provider_query_params(data.get("queryParams"), name, errors)
        if "client_header" in data:
            check_client_header(data.get("client_header"), name, errors)
        if "partner_header" in data:
            check_client_header(data.get("partner_header"), name, errors, key="partner_header")
            if data.get("partner_header") == data.get("client_header"):
                fail(errors, name, "partner_header and client_header must name different headers")
        proposed = set(data.get("proposed_capabilities") or {})
        known = capabilities | proposed

        for ep in data["endpoints"]:
            check_derived_platform(ep, f"{name}:{ep.get('id', '<no id>')}", errors)
            check_partial_override(ep, defaults.get(service), f"{name}:{ep.get('id', '<no id>')}", errors)
            ep = schema.merge(ep, defaults.get(service))
            eid = ep.get("id", "<no id>")
            where = f"{name}:{eid}"
            try:
                row = schema.parse_row(ep, name)
            except schema.CatalogSchemaError as exc:
                fail(errors, name, str(exc))
                continue
            uses.append(violations.Use(str(eid), str(service), ep))
            if loaded is not None and str(eid) in loaded.by_id:
                errors += people_data_errors(loaded.by_id[str(eid)])
                errors += people_answer_errors(loaded.by_id[str(eid)])
                errors += finished_job_errors(loaded.by_id[str(eid)], loaded.by_id)
                errors += linkedin_mark_errors(loaded.by_id[str(eid)])
            tier = parsed[path].tier
            # Ranking and the routed row's disclosure read the charge from the row's `bills_miss`.
            if (adapter_rows.get(eid) or {}).get("billed_miss") and ep.get("bills_miss") is not True:
                fail(errors, where, "an adapter's billed_miss needs a row that declares bills_miss: true")
            check_row(ep, service, tier, adapter_rows, where, errors)
            if row is not None:
                check_price(row, ep, service, where, errors)
                if row.settle is not None and row.settle.usage is not None and row.settle.worst_case is None:
                    warnings.append(f"{where}: settle.usage without settle.worst_case holds only the "
                                    "estimate; declare the most one call can cost")
                if row.provenance is not None and (day := _as_date(row.provenance.checked)) is not None:
                    check_fresh(day, "provenance.checked", where, warnings)
            route_tiers.setdefault((service, ep.get("method"), ep.get("path")), {}) \
                .setdefault(tier, []).append(eid)
            for f in REQUIRED[tier]:
                if not ep.get(f):
                    fail(errors, where, f"missing required field '{f}'")
            check_added(ep, where, errors)
            if args.base is None or eid in changed:
                check_row_text(ep, where, warnings, reflect)
            if eid in seen_ids:
                fail(errors, where, f"duplicate id (also in {seen_ids[eid]})")
            seen_ids[eid] = name
            if ":" in str(eid):
                fail(errors, where, "id must not contain ':', which starts a call variant (`<id>:free`)")
            # extended entries are unmapped by design; one that DOES claim a capability is held to
            # the same referential rules as core, so a hand-promoted entry can't drift
            cap = ep.get("capability", "")
            if cap or tier == "core":
                if cap not in known:
                    fail(errors, where, f"capability '{cap}' not in capabilities.yaml or proposed_capabilities")
            plat = str(cap).split(".")[0] if cap else ep.get("platform", "")
            if plat not in platforms:
                fail(errors, where, f"platform '{plat}' not in capabilities.yaml platforms")
            # `domain` is optional — the loader derives one from the capability id or the path when
            # it is absent. Declaring one overrides that, so it has to be the same SHAPE the derived
            # ones are: one lowercase word, or the platform page grows a section of one.
            # `name` is an optional short DISPLAY title; `summary` stays the provider's own
            # description. Light check only: present ⇒ a non-empty string that fits a row heading.
            nm = ep.get("name")
            if nm is not None and (not isinstance(nm, str) or not nm.strip() or len(nm) > 60):
                fail(errors, where, "name must be a non-empty string of at most 60 chars")
            dom = ep.get("domain")
            if dom is not None and not DOMAIN.fullmatch(str(dom)):
                fail(errors, where, f"domain '{dom}' must be a single lowercase word (a-z0-9_)")
            host = ep.get("host")
            if host is not None:
                if not isinstance(host, str) or not HOST.fullmatch(host):
                    fail(errors, where, "host must be one DNS hostname without a scheme, port, or path")
                elif (provider_config := REGISTRY.get(service)) and provider_config.catalog_targets:
                    try:
                        provider_config.profile_for_catalog_host(host)
                    except ValueError:
                        fail(errors, where, f"host '{host}' is not an approved catalog target for '{service}'")
            check_status_marker(ep, where, endpoint_status, errors)
            inp = ep.get("input") or {}
            check_param_specs(ep, where, errors)
            check_fixed(ep, where, errors)
            check_strict_query(ep, where, errors)
            check_strict_body(ep, where, errors)
            check_body_allowlist(ep, where, errors)
            check_formerly(ep, where, errors)
            check_platform_auth(ep, where, errors)
            check_public_provider_row(ep, REGISTRY.get(service), where, errors)
            if "platform_request" in ep:
                check_platform_request(ep["platform_request"], inp, where, errors)
            check_path_enum_pins(ep, where, errors)
            if "team_label" in ep:
                check_team_label(ep["team_label"], inp, where, errors)
            if "caller_email" in ep:
                check_caller_email(ep["caller_email"], inp, where, errors)
            effective_async = ep.get("async")
            if effective_async is not None:
                check_async_descriptor(effective_async, where, str(service), endpoint_index, errors)
                terminal_ex = ep.get("terminal_example_response")
                if terminal_ex is not None and not (CATALOG / str(terminal_ex)).is_file():
                    fail(errors, where, f"terminal_example_response '{terminal_ex}' does not exist")
            elif ep.get("terminal_example_response") is not None:
                fail(errors, where, "terminal_example_response requires an async descriptor")
            if ep.get("resource_ownership") is not None:
                check_resource_ownership(ep["resource_ownership"], where, inp, errors)
            if ep.get("managed_resource") is not None:
                check_managed_resource(ep["managed_resource"], where, inp, errors)
            if ep.get("result_links") is not None:
                check_result_links(ep["result_links"], where, ep.get("example_response"), errors)
            if "spooled_response" in ep:
                check_spooled_response(ep, effective_async, where, errors)
            if ep.get("example_response"):
                check_example_file(CATALOG / str(ep["example_response"]), where, errors)
            if ep.get("verified"):
                ex = ep.get("example_response")
                if not ex:
                    fail(errors, where, "verified but no example_response")
                elif not (CATALOG / ex).is_file():
                    fail(errors, where, f"example_response '{ex}' does not exist")
                if not ep.get("test_request"):
                    fail(errors, where, "verified but no test_request (nothing to re-verify with)")
            claimed = [s for s in STATES if ep.get(s)]
            if len(claimed) > 1 and (eid, "states") in violations.load().rejected:
                hits.add((eid, "states"))
            elif len(claimed) > 1:
                fail(errors, where, f"claims {len(claimed)} states at once: {claimed} — "
                                    "verified/unverified/untestable/skipped are exclusive")
            if tier == "extended":
                # "been through the pipeline" = a run either built it a request or recorded an
                # outcome for it. A freshly ingested entry that has never been verified has
                # neither, and is left alone.
                touched = ep.get("test_request") or any(s in ep for s in STATES)
                if touched and not claimed:
                    empty = [s for s in STATES if s in ep]
                    fail(errors, where, f"no endpoint state: {sorted(empty)} present but empty"
                         if empty else "has a test_request but no verified/unverified/untestable/"
                                       "skipped saying what happened when it was called")
                if ep.get("untestable") and ep.get("test_request"):
                    # `untestable` means no call is possible — but catalog_verify.py --extended
                    # replays anything that HAS a test_request, so the pair is not just a
                    # contradiction on paper: it gets the endpoint called, and billed, by a
                    # re-verification run that was told it was uncallable.
                    fail(errors, where, "untestable but carries a test_request — a re-verify run "
                                        "would call it anyway; drop one of the two")

        if extended_file:
            # extended files are machine-generated from PUBLIC specs and public target ids (TikTok
            # secUids, WeChat export ids, CDN URIs, pagination cursors) — long opaque strings that
            # pattern-match as secrets endlessly. Credentials only ever travel via TREG_CATALOG_CRED
            # env in the verify scripts, so here only the unambiguous leak shape is flagged.
            for m in re.finditer(r"Bearer\s+[A-Za-z0-9+/_=-]{16,}", text):
                fail(errors, name, f"credential literal in file: '{m.group(0)[:24]}…'")
            continue
        for m in LEAK.finditer(text):
            if looks_like_secret(m.group(0)):
                fail(errors, name, f"possible credential literal in file: '{m.group(0)[:24]}…'")

    # The same operation must not ship in both tiers — core wins and the extended copy is a bug,
    # except for the param-multiplexed providers where one URL is legitimately many jobs.
    for (svc, method, path), tiers in route_tiers.items():
        if svc in PARAM_MULTIPLEXED or not (tiers.get("core") and tiers.get("extended")):
            continue
        fail(errors, f"{svc} {method} {path}",
             f"shipped in BOTH tiers — core {tiers['core']} duplicates extended {tiers['extended']}; "
             f"drop the extended copy (core wins) or fix the ingester's core_routes dedup")
    if not only:
        errors += violations.audit(uses, docs, hits)
        if loaded is not None:
            errors += routed_people_data_errors(loaded)
            errors += people_job_errors(loaded)
            errors += result_link_errors(loaded)
            errors += stale_answer_exceptions(loaded)
        check_routing(errors, endpoint_index, warnings)

    for e in errors:
        print(e)
    for w in warnings:
        print(f"WARN {w}")
    print(f"{'FAIL' if errors else 'OK'} — {len(files)} provider file(s), {len(seen_ids)} endpoint(s), "
          f"{len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
