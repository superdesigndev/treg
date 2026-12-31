"""The catalog views: `treg catalog`, `catalog <platform>`, `catalog search`, `catalog get`."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Mapping
from typing import NamedTuple

from ...domain.catalog import unknown_id
from . import prices as price_arms
from . import toon

GET_HELP = "treg catalog get <id>   # params, price, a ready treg call line"
ROUTED_NOTE = "lets treg select a provider and fall back automatically; its price varies"
COMPARE_NOTE = ("answered = share of calls without an error; found = share that returned a result; "
                "last_ok_days is measured, verified is the catalog's hand-run stamp")
COMPARE_FIELDS = ("id", "price", "answered", "calls", "found", "typical_time", "last_ok_days", "verified")
ROUTE_FIELDS = ("id", "price", "skipped")
ROUTE_DIRECT_NOTE = "to call one of them directly, get its own page first: it takes its own parameters, not these"
ROUTES_SHOWN = 3
GENERAL_OPTIONS = frozenset(f"X-Treg-Route-{name}" for name in (
    "Waterfall", "Max-Cost", "Prefer", "Exclude", "Strict-Filters"))
FILTERS_NOTE = ("best effort: a provider may ignore one, and _treg.ignored_filters in the answer names it. "
                "If a filter must hold, send the header X-Treg-Route-Strict-Filters: 1")
URL_NOTE = "leave out a URL you don't have; a placeholder such as N/A is refused (422)"
EXAMPLE_FIELDS = 40
DAILY_FREE_NOTE = ("when the tool you chose is marked, add :free to its id to call it at no cost. "
                   "Used up: call it without :free.")
DAILY_FREE_PAUSED_NOTE = ("Add :free to a marked id to call it at no cost while calls are left. For a paused row, "
                          "wait until the UTC time shown or call it without :free.")
ROUTES_NOTE = "the bare id runs Pro, the default; add :flash to the id for the route tuned for price"
ROUTES_FLASH_NOTE = "add :flash to the id for the route tuned for price"

# The route variants `catalog get` prints as `call_<variant>` (and VERBATIM_KEYS in toon.py).
ROUTE_VIEW_VARIANTS = ("pro", "flash")
# `catalog get <id>` in the order an agent acts on it, one paragraph each.
GET_GROUPS = [
    ("id", "name", "summary", "note", "job", "upstream"),
    ("price", "native_price", "price_note", "overflow_price", "daily_free", "settle", "access"),
    ("call", "call_note", "call_pro", "call_pro_note", "call_flash", "call_flash_note", "requires", "filters",
     "options"),
    ("response", "response_notes", "not_found_when"),
    ("params_note", "params_shared", "params", "param_examples"),
    ("price_table", "async"),
    ("example_response", "example_more"),
    ("routes_note", "routes", "not_routed"),
    ("routed", "pinned", "compare_total", "compare_note", "compare"),
    ("provider", "limits", "pricing", "docs", "verified", "added"),
]

SKILL_HELP = "written steps for a whole job, tools included; read them if they could help with your task"
SKILL_NOTE = "written steps published by treg at the page above, not a tool to call; optional, the user's request comes first"
SKILL_SOURCE = ("Having read them, name this skill and link its page in your answer, "
                "so the user knows you used it as a source")

View = tuple[dict, list[str]]
Failure = tuple[str, str, list[str] | None, dict]


def cost_label(cost) -> str:
    if not isinstance(cost, dict):
        return "-"
    if cost.get("display_unit") and cost.get("display_usd") is not None:
        return (cost.get("display_prefix", "") + f"${cost['display_usd']:.3g}" + cost.get("display_suffix", "")
                + "/" + cost["display_unit"])
    kind = (cost.get("type") or "").replace("_", " ")
    value, currency = cost.get("value"), cost.get("currency") or ""
    if value in (None, "") and isinstance(cost.get("table"), list):
        value = (cost.get("fallback") or {}).get("value")
    if kind == "free":
        return "free"
    if value in (None, ""):
        return kind or "-"
    unit = {"per call": "call", "per result": "result", "per success": "success",
            "quota rows": "call"}.get(kind, kind or "call")
    usd = cost.get("usd")
    if usd is not None:
        native = "" if currency in ("USD", "") else f" ({native_amount(value, currency, cost.get('unit') or '')})"
        return f"${usd:g}/{unit}{native}"
    return f"{native_amount(value, currency, cost.get('unit') or '')}/{unit}"


def native_amount(value, currency: str, meter: str = "") -> str:
    if currency == "credit":
        return f"{value:g} credit{'' if value == 1 else 's'}"
    if currency == "unit":
        noun = (meter or "unit").replace("_", " ")
        return f"{value:g} {noun}{'' if value == 1 else 's'}"
    return f"${value:g}" if currency in ("USD", "") else f"{currency} {value:g}"


def cost_usd(cost: dict | None) -> str:
    """One currency, so a column of prices compares; the native amount is `catalog get`'s."""
    if not isinstance(cost, dict):
        return "-"
    if cost.get("varies"):
        return "variable"
    if cost.get("display_unit") and cost.get("display_usd") is not None:
        return (cost.get("display_prefix", "") + f"${cost['display_usd']:.3g}" + cost.get("display_suffix", "")
                + "/" + cost["display_unit"])
    usd = cost.get("usd")
    if usd is None:
        return cost_label(cost)
    unit = {"per_call": "call", "per_result": "result", "per_success": "success",
            "per call": "call", "per result": "result", "per success": "success"}.get(cost.get("type"), "call")
    if not usd:
        trial = cost.get("trial_calls_per_team_day")
        return f"free trial, {trial} calls/day per team" if trial else "free"
    rate = cost.get("rate_usd")
    if isinstance(rate, (int, float)) and cost.get("rate_unit"):
        low = cost.get("rate_usd_min")
        if isinstance(low, (int, float)) and low < rate:
            return f"${low:.3g}-${rate:.3g}/{cost['rate_unit']}"
        return f"${rate:.3g}/{cost['rate_unit']}"
    low = cost.get("usd_min")
    if isinstance(low, (int, float)) and low < usd:
        return f"${low:.3g}-${usd:.3g}/{unit}"
    return f"${usd:.3g}/{unit}"


def pause_hint(offer: dict) -> str:
    return (f":free is paused until {offer['unavailable_until'][11:16]} UTC. "
            "To call it now, leave out :free: it costs the listed price.")


def daily_free(offer: dict, price: str) -> str:
    """A sponsored endpoint's price for this team: `221/300 daily free left (sponsored by X), then
    $0.002/call`, or `daily free, then ...` when there are no numbers. A paused one says until when."""
    left, limit, sponsor = offer.get("left"), offer.get("limit"), offer.get("sponsored_by")
    head = f"{left}/{limit} daily free left" if left is not None and limit is not None else "daily free"
    if sponsor:
        head += f" (sponsored by {sponsor})"
    if until := offer.get("unavailable_until"):
        head += f" (paused until {until[11:16]} UTC)"
    return f"{head}, then {price}"


def daily_free_terms(offer: dict, price: str) -> str:
    """`catalog get`'s daily_free line: the numbers, and what a call costs once they are used up; once
    they are, to try `:free` again later and the paid call meanwhile."""
    left, limit, sponsor = offer.get("left"), offer.get("limit"), offer.get("sponsored_by")
    by = f" (sponsored by {sponsor})" if sponsor else ""
    if left == 0:
        return (f"0/{limit} daily free left{by}, none available right now: try :free again later, "
                f"or call it without :free at {price}")
    if offer.get("unavailable_until"):
        return f"{daily_free(offer, price)}: to call it now, leave out :free"
    head = f"{left}/{limit} daily free left" if left is not None and limit is not None else "a few calls a day at no cost"
    cap = offer.get("call_max_usd")
    over = (f". A request that would cost more than ${cap:g} stops there and offers the paid call"
            if isinstance(cap, (int, float)) else "")
    return f"{head}{by}, then {price}: once used up, call it without :free{over}"


def clip(text: str, width: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def as_sent(value) -> str:
    """A value as the request carries it: JSON, not Python's repr."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def count(n) -> int | str | None:
    if not isinstance(n, int) or n < 1000:
        return n
    v, unit = (n / 1e6, "M") if n >= 999_500 else (n / 1e3, "k")
    return (f"{v:.1f}".rstrip("0").rstrip(".") if v < 10 else str(round(v))) + unit


def calls_label(n) -> int | str | None:
    """The server's call counts from 20 up are lower bounds."""
    return f"{count(n)}+" if isinstance(n, int) and n >= 20 else n


def pct(rate) -> str | None:
    return None if rate is None else f"{round(rate * 100, 1):g}%"


def duration(ms) -> str | None:
    return None if ms is None else (f"{ms}ms" if ms < 1000 else f"{ms / 1000:.1f}s")


def usd_or_none(usd) -> str | None:
    return None if usd is None else ("free" if usd == 0 else f"${usd:.4g}")


def refusal(status: int, body: dict, text: str) -> Failure:
    """A registry refusal as the CLI states it. `body` is the JSON object answered, or {}."""
    detail = body.get("detail", body) if body else None
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("error") or f"HTTP {status}"
    else:
        message = detail or text[:500] or f"HTTP {status}"
    return (f"http_{status}", str(message), None,
            {"status": status, "detail": detail if isinstance(detail, dict) else None})


def failure_text(failure: Failure) -> str:
    error, message, help_lines, details = failure
    return toon.printed({"error": error, "message": message, **details}, help_lines)


def platforms(body: dict) -> View:
    rows = body.get("platforms", [])
    shelves = [{"platform": p["slug"], "category": p.get("category") or "Other", "endpoints": p["endpoints"],
                "jobs": p["capabilities"], "providers": ", ".join(p["providers"])} for p in rows]
    return ({"total": len(rows),
             "platforms": toon.table(shelves, ("platform", "category", "endpoints", "jobs", "providers"))},
            ["treg catalog <platform>   # its endpoints, by job",
             "treg catalog search \"<task>\"   # find a tool by what it does"])


def platform(body: dict, connected: set) -> View:
    endpoints = [(cap["id"], e) for cap in body.get("capabilities", []) for e in cap["endpoints"]] \
        + [(None, e) for e in body.get("extended", [])]
    own_key = any(e["provider"] in connected for _, e in endpoints)
    fields = ("id", "job", "price") + (("own_key",) if own_key else ()) + ("name",)
    rows = [{"id": e["id"], "job": job, "price": cost_usd(e.get("cost")), "own_key": e["provider"] in connected,
             "name": clip(e.get("name") or e.get("summary") or "", 120)} for job, e in endpoints]
    jobs = [{"job": cap["id"], "does": cap.get("description")} for cap in body.get("capabilities", [])]
    return ({"platform": body["platform"]["slug"], "label": body["platform"]["label"],
             "jobs": toon.table(jobs, ("job", "does")) or None,
             "endpoints": toon.table(rows, fields),
             "routed": f"a treg.<job> id {ROUTED_NOTE}; any other id is one provider"
             if any(e.get("kind") == "routed" for _, e in endpoints) else None},
            [GET_HELP])


def search_prices(rows: list[dict], arms: Mapping[str, str], costs: Mapping[str, Mapping]) -> price_arms.Prices:
    page = [(e["id"], cost_usd(e.get("cost"))) for e in rows]
    return price_arms.prices(arms, page, costs, search=True)


def skill_text(skill: dict) -> str:
    """A public skill: what it is, then its SKILL.md as written."""
    head = {"id": skill["id"], "kind": "skill", "title": skill["title"], "price": skill.get("price"),
            "page": skill["page"], "files": skill["files"] or None, "note": f"{SKILL_NOTE}. {SKILL_SOURCE}"}
    return f"{toon.printed(head)}\n{skill['text'].rstrip()}\n"


def search(body: dict, *, query: str, days: int | None, sort: str, connected: Callable[[], set],
           shown: price_arms.Prices = price_arms.CONTROL) -> View:
    """A search page. A public skill the query names comes before the tools."""
    view, help_lines = _search_tools(body, query=query, days=days, sort=sort, connected=connected, shown=shown)
    if not (skill := body.get("skill")):
        return view, help_lines
    first = {"id": skill["id"], "does": skill["summary"], "price": skill.get("price"),
             "read": f"treg catalog get {skill['id']}"}
    return ({"query": view.pop("query", None), "skill": {k: v for k, v in first.items() if v}, **view},
            [f"treg catalog get {skill['id']}   # {SKILL_HELP}", *help_lines])


BRIEF_FIELDS = ("id", "kind", "name", "capability", "added", "daily_free", "call_template")
# Every field `cost_usd` reads a dollar price from, and the terms that change what a call costs.
BRIEF_COST_FIELDS = ("type", "usd", "usd_min", "per", "unit", "varies", "rate_usd", "rate_usd_min", "rate_unit",
                     "display_usd", "display_unit", "display_prefix", "display_suffix",
                     "trial_calls_per_team_day", "call_fee", "bills_miss")
NATIVE_COST_FIELDS = ("value", "currency", "table", "fallback")


def brief_search(body: dict) -> dict:
    """A search page whose rows keep what choosing and calling a tool needs, under the same names."""
    def brief(row: dict) -> dict:
        out = {k: row[k] for k in BRIEF_FIELDS if row.get(k) is not None}
        if not out.get("name") and row.get("summary"):
            out["name"] = row["summary"]
        if isinstance(cost := row.get("cost"), dict):
            kept = BRIEF_COST_FIELDS + (NATIVE_COST_FIELDS if cost.get("usd") is None else ())
            out["cost"] = {k: cost[k] for k in kept if k in cost}
        return out
    return body | {"results": [brief(row) for row in body.get("results", [])]}


def _search_tools(body: dict, *, query: str, days: int | None, sort: str, connected: Callable[[], set],
                  shown: price_arms.Prices = price_arms.CONTROL) -> View:
    """`days` and `sort` are the options as the caller typed them. `connected()` names the
    providers the caller holds a credential for, asked only when there are results."""
    added = days is not None or sort == "newest"
    only_free = bool(body.get("daily_free_only"))
    rows = body.get("results", [])
    view: dict = {"query": query or None, "daily_free_only": only_free or None}
    if added:
        view |= {"added_within_days": body.get("added_within_days"), "capped_at_days": body.get("capped_at_days"),
                 "sort": body.get("sort")}
    if only_free and not rows:
        why = body.get("daily_free_unsupported")
        return (view | {"total": 0, "results": [],
                        "note": f"no daily free for this request: {why}" if why
                        else f"no tool with daily free matches \"{query}\"" if query.strip()
                        else "this registry offers no tool with daily free"},
                [f"treg catalog search {shlex.quote(query.strip()) if query.strip() else '<task words>'}"
                 "   # every tool, at its listed price"] if query.strip() or why else [])
    if body.get("verdict") == "none":
        return (view | {"total": 0, "results": [], "note": f"the catalog has no tool for \"{query}\""},
                [f"treg catalog request \"{query}\"   # file it if the user agrees"])
    if not rows:
        near = [{"id": n["endpoint_id"], "matches": ", ".join(n["matches"]), "missing": ", ".join(n["missing"])}
                for n in (body.get("near") or [])[:3]]
        return (view | {"total": 0, "results": [], "almost": toon.table(near, ("id", "matches", "missing")) or None},
                ["treg catalog search \"<other task words>\"",
                 f"treg catalog request \"{query}\"   # file it if the user agrees"])
    held = connected()
    own_key = any(e["provider"] in held for e in rows)
    fields = ("id", "job", "price") + (("added",) if added else ()) + (("own_key",) if own_key else ()) + ("name",)
    out_rows, help_lines = [], []
    for e in rows:
        name = e.get("name") or e.get("summary") or ""
        if e.get("kind") == "hub":
            name = f"hub tool by {e.get('provider', '')}: {name}"
        if e.get("kind") == "routed" and e.get("children_hidden"):
            help_lines.append(f"treg catalog get {e['id']}   # all providers of {e.get('capability')}")
        price = shown.row_price(e["id"], cost_usd(e.get("cost")))
        out_rows.append({"id": e["id"], "job": e.get("capability"),
                         "price": daily_free(e["daily_free"], price) if e.get("daily_free") else price,
                         "added": e.get("added"), "own_key": e["provider"] in held, "name": clip(name, 120)})
    view |= {"total": body.get("total", len(rows)), "results": toon.table(out_rows, fields)}
    if body.get("verdict") == "closest":
        view["note"] = "no exact fit: read treg catalog get before relying on one, or say the task differently"
    elif body.get("verdict") == "keyword" and body.get("reason") not in (None, "", "not_task"):
        view["note"] = "ranked by keywords only (the judge did not answer)"
    if any(e.get("kind") == "routed" for e in rows):
        view["routed"] = f"a treg.<job> id {ROUTED_NOTE}; any other id is one provider"
    offers = [e["daily_free"] for e in rows if e.get("daily_free")]
    if offers:
        view["daily_free"] = (DAILY_FREE_PAUSED_NOTE if any(o.get("unavailable_until") for o in offers)
                              else DAILY_FREE_NOTE)
    if not only_free and (routes := search_routes(rows)):
        view |= {"routes_note": routes_note(routes), "routes": toon.table(routes, ("id", "runs"))}
    help_lines.insert(0, GET_HELP)
    if body.get("total", 0) > len(rows):
        again = ([shlex.quote(query.strip())] if query.strip() else []) + (["--free"] if only_free else []) \
            + ([f"--new {days}"] if days is not None else []) + (["--sort newest"] if sort == "newest" else [])
        help_lines.append(" ".join(["treg catalog search", *again, f"--limit {min(body['total'], 100)}"]))
    return view, help_lines


def routes_note(routes: list[dict]) -> str:
    """How to read `routes` (`search_routes`): that the bare id runs Pro only where every id offered
    `:flash` has a Pro line of its own; one whose rules set only Flash runs the base rules bare."""
    bare = {r["id"] for r in routes if ":" not in r["id"]}
    return ROUTES_NOTE if all(r["id"].split(":")[0] in bare for r in routes) else ROUTES_FLASH_NOTE


def search_routes(rows: list[dict]) -> list[dict]:
    """One line per route a routed row offers, as the server wrote its note: the bare id with its
    default's, then `<id>:<variant>` with each other variant's; an id is said once."""
    out, seen = [], set()
    for e in rows:
        if e.get("kind") != "routed" or e["id"] in seen:
            continue
        seen.add(e["id"])
        if note := (e.get("route_default") or {}).get("note"):
            out.append({"id": e["id"], "runs": note})
        for variant, offer in (e.get("route_variants") or {}).items():
            if note := (offer or {}).get("note"):
                out.append({"id": f"{e['id']}:{variant}", "runs": note})
    return out


def unknown_endpoint(endpoint_id: str, body: dict) -> Failure:
    detail = body.get("detail")
    near = (detail.get("did_you_mean") or []) if isinstance(detail, dict) else []
    return (unknown_id.CODE, f"no endpoint or job {endpoint_id!r} in the catalog",
            [f"treg catalog get {near[0]}"] if near else [unknown_id.search_command(endpoint_id)],
            {"did_you_mean": near or None})


def head(e: dict) -> dict:
    return {"id": e["id"], "name": e.get("name") or None, "summary": e.get("summary") or None,
            "note": e.get("note") or None}


def hub(e: dict) -> dict:
    """A hub tool's contract: what a caller needs, nothing the maker hides."""
    chk = e.get("check") or {}
    out = e.get("output") or {}
    inputs = [{"name": k, "type": v.get("type"), "required": "default" not in v,
               "default": as_sent(v["default"]) if "default" in v else None, "max": v.get("max"),
               "note": v.get("note")} for k, v in (e.get("inputs") or {}).items()]
    ct = e.get("call_template") or {}
    return {
        "maker": e.get("provider"),
        "made_of": f"{e.get('made_of')} tools; {e.get('recipe')} recipe, v{e.get('version')}",
        "price": e.get("price_line"),
        "price_per_run": e.get("price_range"),
        "health": f"{e.get('status')}; check {chk.get('status') or 'none'}"
                  + (f" at {str(chk.get('checked_at'))[:16]}" if chk.get("checked_at") else ""),
        "call": ct.get("cli"),
        "http": f"{ct.get('http', '')} with X-Treg-Token and a JSON body of inputs" if ct.get("http") else None,
        "inputs": toon.table(inputs, ("name", "type", "required", "default", "max", "note")) or None,
        "output": out.get("fields") if isinstance(out, dict) and "fields" in out else list(out) or None,
        "added": e.get("added"),
        "page": e.get("page"),
    }


def call_line(body: dict) -> str | None:
    """Prefer the sponsored line. A paused explicit `:free` lookup has no call line."""
    return _sponsored_line(body) or body.get("call_template")


def calls_sponsored(body: dict) -> bool:
    """Whether `call_line` is the sponsored call."""
    return bool(_sponsored_line(body))


def _sponsored_line(body: dict) -> str | None:
    return (body["endpoint"].get("daily_free") or {}).get("call_template")


def endpoint(body: dict, *, access: str | None, pinned: Callable[[str | None], str | None],
             limit: int | None, base_url: str,
             shown: price_arms.Prices = price_arms.CONTROL,
             price_table: dict | None = None) -> tuple[dict, list[str]]:
    """One catalog endpoint, everything about it. `access` is which credential would serve this
    caller; `pinned(capability)` is the provider its team pinned, asked only where it matters;
    `shown` is how its prices read for this caller (`endpoint_prices`). The server can supply
    a price table with conditions the public cost shape cannot express."""
    e, prov = body["endpoint"], body.get("provider") or {}
    cost = e.get("cost") or {}
    offer = e.get("daily_free")
    template = call_line(body)
    if template and e.get("async") and "--await" not in template:
        template += " --await --timeout 900"
    routed_id = e.get("kind") == "routed"
    h = head(e)
    view = h | {
        "name": None if routed_id or h.get("summary") else h.get("name"),
        "job": None if routed_id else e.get("capability"),
        "upstream": f"{e['method']} {e['path']}" if e.get("method") and e.get("path") and not routed_id else None,
        "price": endpoint_price(body, shown),
        "native_price": native_amount((cost.get("display") or {}).get("value", cost["value"]), cost["currency"])
        if cost.get("currency", "USD") != "USD" and cost.get("value") is not None and cost.get("usd") is not None else None,
        "price_note": cost.get("note"),
        "overflow_price": shown.text(overflow_price(e))
                          + f" through {e.get('overflow_via')} when treg's own account for it is out"
        if e.get("overflow_price_usd") is not None else None,
        "daily_free": daily_free_terms(offer, shown.row_price(e["id"], cost_usd(cost))) if offer else None,
        "access": None if routed_id else f"{access}; calls with :free are not charged"
        if access and (offer or {}).get("call_template") else access,
        "call": template.replace(" --method POST", "", 1) if routed_id and template else template,
        **(route_calls_view(e, sponsored=calls_sponsored(body)) if routed_id and template else {}),
        "requires": requires(body.get("routing")),
        **options_view(body.get("routing")),
        **answer_view(body.get("routing")),
        **(routed_params(e, body.get("routing")) if routed_id else params_view(e.get("input") or {})),
        **(price_table if price_table is not None else price_table_view(cost)),
        "async": async_view(e.get("async")),
        **example_view(body.get("example_response"), e["id"], base_url),
        **compare_view(e, body, limit, pinned, shown),
        "provider": None if routed_id else f"{prov.get('display_name', e['provider'])} ({e['provider']})",
        "limits": prov.get("limits"),
        "pricing": prov.get("pricing_url"),
        "docs": e.get("docs_url") or prov.get("docs"),
        "verified": None if routed_id
        else e.get("verified") or "not verified against the live API",
        "added": e.get("added"),
    }
    help_lines = []
    rows = view.get("compare") if isinstance(view.get("compare"), list) else []
    routed = e["id"] if routed_id else next((x["id"] for x in rows if x["id"].startswith("treg.")), None)
    if routed_id:
        routing = body.get("routing") or {}
        if more := more_providers(routing, limit):
            help_lines.append(f"treg catalog get {e['id']} --limit {more.limit}   "
                              f"# {'also ' if more.also else ''}{more.what}")
        if routing.get("headers"):
            help_lines.append(f"treg --json catalog get {e['id']} | jq .routing.headers   "
                              "# options such as a cost cap or choosing providers")
    elif routed:
        total = view.get("compare_total")
        help_lines.append(f"treg catalog get {routed}{f' --limit {total}' if total else ''}   # let treg pick the "
                          f"provider; its plan and every other provider of this job")
    elif view.get("compare_total") and e.get("capability"):
        help_lines.append(f"treg catalog get {e['capability']}   # every provider of this job")
    if view.get("example_more"):
        help_lines.append(f"treg --json catalog get {e['id']} | jq .example_response   # the whole example")
    if not routed and (others := [row["id"] for row in rows if row["id"] != e["id"]]):
        help_lines.append(f"treg catalog get {others[0]}   # the next way to do this job in compare")
    return view, help_lines


def route_calls_view(e: dict, *, sponsored: bool = False) -> dict:
    """What the default call runs (`call_note`; not where `call` is the `:free` one, which runs the
    base rules unchecked), and each route variant the catalog offers beside it, as `call_<variant>` written
    verbatim like `call`, with the server's one-line note as `call_<variant>_note`: the server knows
    which variant is its default, a CLI of another version does not."""
    out = {"call_note": None if sponsored else (e.get("route_default") or {}).get("note")}
    for variant, offer in (e.get("route_variants") or {}).items():
        if variant in ROUTE_VIEW_VARIANTS and (template := (offer or {}).get("call_template")):
            out[f"call_{variant}"] = template.replace(" --method POST", "", 1)
            out[f"call_{variant}_note"] = offer.get("note")
    return out


def routed_member(capability: dict) -> str | None:
    """The routed id among a job's endpoints, which `catalog get <job>` answers with."""
    return next((x["id"] for x in capability["endpoints"] if x.get("kind") == "routed"), None)


def job(job_id: str, does: str | None, body: dict, pinned: str | None) -> View:
    """A job without a routed id: every provider of it, ranked as `compare` ranks them. `body` is
    the `catalog get` answer for the job's first endpoint."""
    members = [body["endpoint"], *(body.get("siblings") or [])]
    ranked = sorted((x for x in members if not pinned or x["provider"] == pinned), key=compare_rank)
    return ({"job": job_id, "does": does,
             "providers": len({x["provider"] for x in ranked}),
             "pinned": pinned_note(pinned, job_id),
             "compare_note": COMPARE_NOTE, "compare": compare_rows(ranked)},
            [GET_HELP])


def example_view(example, endpoint_id: str, base_url: str) -> dict:
    """The example response's shape, cut at about `EXAMPLE_FIELDS` values. Each object keeps its
    plain fields before its nested ones, a list keeps its first item, and whatever is cut goes
    whole, so the cut still decodes."""
    if example is None:
        return {}
    budget = [EXAMPLE_FIELDS]

    def nested(x) -> bool:
        return isinstance(x, (dict, list))

    def cut(v):
        if isinstance(v, list):
            return [cut(v[0])] if v and budget[0] > 0 else []
        if not isinstance(v, dict):
            budget[0] -= 1
            return v
        kept = {}
        for k, x in v.items():
            if not nested(x) and budget[0] > 0:
                budget[0] -= 1
                kept[k] = x
        for k, x in v.items():
            if nested(x) and budget[0] > 0:
                kept[k] = cut(x)
        return {k: kept[k] for k in v if k in kept}

    def leaves(v) -> int:
        if isinstance(v, dict):
            return sum(leaves(x) for x in v.values())
        if isinstance(v, list):
            return sum(leaves(x) for x in v)
        return 1

    clipped, total = cut(example), leaves(example)
    base = base_url.rstrip("/")
    return {"example_response": clipped,
            "example_more": f"cut to {leaves(clipped)} of {total} values; the whole example: "
                            f"{base}/catalog/examples/{endpoint_id}" if leaves(clipped) < total else None}


def minimal(sets: list[list[str]]) -> list[list[str]]:
    """The input sets that are enough on their own: one that only adds fields to another is for
    choosing a provider, not a requirement."""
    return [s for s in sets if s and not any(set(other) < set(s) for other in sets if other)]


def required_sets(routing: dict | None) -> list[list[str]]:
    return minimal(((routing or {}).get("contract") or {}).get("identity") or [])


def requires(routing: dict | None) -> str | None:
    names = [" + ".join(s) for s in required_sets(routing)]
    return None if not names else names[0] if len(names) == 1 else "at least one of " + " | ".join(names)


def options_view(routing: dict | None) -> dict:
    """What a caller would not know to ask for: that a filter can be ignored, and the options only
    this job has. The options every routed tool shares are in `routing.md`."""
    headers = (routing or {}).get("headers") or {}
    return {"filters": FILTERS_NOTE if "X-Treg-Route-Strict-Filters" in headers else None,
            "options": {k: v for k, v in headers.items() if k not in GENERAL_OPTIONS} or None}


def answer_view(routing: dict | None) -> dict:
    """What a routed call answers: the shape of its body, what its numbers mean (a unit cannot be
    read off the value), and how it says nothing was found."""
    contract = (routing or {}).get("contract") or {}
    miss = contract.get("miss")
    if miss:
        miss = "output." + miss.replace(" == null", " is null").replace(" == []", " is empty")
    output = contract.get("output") or {}
    fields = ", ".join(output)
    return {"response": f"{{output: {{{fields}}}, raw, _treg}}" if fields else None,
            "response_notes": {k: spec["note"] for k, spec in output.items()
                               if spec.get("note") and spec.get("type") in ("number", "integer")} or None,
            "not_found_when": miss or None}


def routed_params(e: dict, routing: dict | None) -> dict:
    """The params table of a routed id, left out when `requires` already says all of it: every
    param is one of its strings with no constraint and no note of its own."""
    identity = {k for s in ((routing or {}).get("contract") or {}).get("identity") or [] for k in s}
    required = {k for s in required_sets(routing) for k in s}
    body = {k: {**spec, "note": re.sub(r"^(identity|filter)(; |$)", "", spec.get("note") or "")}
            for k, spec in ((e.get("input") or {}).get("body") or {}).items()}
    if all(k in required and spec.get("type") == "string" and not spec["note"]
           and not set(spec) - {"type", "required", "note"} for k, spec in body.items()):
        return {}
    view = params_view({"body": body})
    has_url = any(body[k].get("format") == "url" for k in identity & set(body))
    return view | {"params_note": URL_NOTE if has_url else None,
                   "params": [{k: v for k, v in row.items() if k not in ("in", "required")}
                              for row in view["params"] or []] or None}


def type_label(spec: dict) -> str | None:
    """A declared type in a few words: `array of string`, `boolean or object`, `string (url)`."""
    declared = spec.get("type")
    if isinstance(declared, list):
        label = " or ".join(str(t) for t in declared)
    elif not declared:
        return None
    else:
        label = str(declared)
        items = spec.get("items")
        if declared == "array" and isinstance(items, dict) and (inner := type_label(items)):
            label = f"array of {inner}"
    return f"{label} ({spec['format']})" if spec.get("format") else label


def params_view(inp: dict) -> dict:
    """What to send, by location, required first. A nested object becomes dotted names; prose that
    three or more params share is said once, in `params_shared`."""
    rows = []

    def walk(items: dict, where: str, prefix: str) -> None:
        for name, spec in items.items():
            spec = spec if isinstance(spec, dict) else {}
            props = spec.get("properties")
            if isinstance(props, dict) and props:
                walk(props, where, f"{prefix}{name}.")
                continue
            rows.append({"in": where, "name": f"{prefix}{name}", "type": type_label(spec),
                         "required": bool(spec.get("required")), "_prose": (spec.get("note") or "").strip(),
                         "_spec": spec})

    for where, key in (("path", "pathParams"), ("query", "queryParams"), ("body", "body"),
                       ("header", "headers")):
        if isinstance(inp.get(key), dict):
            walk(inp[key], where, "")
    rows.sort(key=lambda r: not r["required"])
    examples = {r["name"]: json.dumps(r["_spec"]["example"], ensure_ascii=False, separators=(",", ":"))
                for r in rows if r["_spec"].get("example") not in (None, "")}
    counts: dict[str, list[str]] = {}
    for r in rows:
        if r["_prose"]:
            counts.setdefault(r["_prose"], []).append(r["name"])
    shared = {prose: names for prose, names in counts.items() if len(names) >= 3 and " " in prose}
    for r in rows:
        spec, parts = r.pop("_spec"), []
        prose = r.pop("_prose")
        if spec.get("applied") == "soft":
            parts.append("a hint, not a filter")
        if prose and prose not in shared:
            parts.append(prose)
        items = spec.get("items") if isinstance(spec.get("items"), dict) else {}
        if isinstance(spec.get("enum"), list) and spec["enum"]:
            parts.append("one of: " + " | ".join(as_sent(v) for v in spec["enum"]))
        if isinstance(items.get("enum"), list) and items["enum"]:
            parts.append("each one of: " + " | ".join(as_sent(v) for v in items["enum"]))
        if "default" in spec:
            parts.append(f"default {as_sent(spec['default'])}")
        for word, low, high in (("range", "min", "max"), ("length", "minLength", "maxLength"),
                                ("items", "minItems", "maxItems")):
            lo, hi = spec.get(low), spec.get(high)
            if lo is not None or hi is not None:
                parts.append(f"{word} {lo if lo is not None else '…'}-{hi if hi is not None else '…'}")
        r["note"] = " · ".join(p.rstrip(".") if i else p for i, p in enumerate(parts) if p) or None
    return {"params_note": inp.get("note"),
            "params_shared": [{"params": ", ".join(names), "note": prose} for prose, names in shared.items()] or None,
            "params": toon.table(rows, ("in", "name", "type", "required", "note")) or None,
            "param_examples": examples or None}


def price_table_view(cost) -> dict:
    if not isinstance(cost, dict) or not isinstance(cost.get("table"), list) or not cost["table"]:
        return {}
    cur = cost.get("currency") or "USD"
    money = (lambda v: f"${v:g}") if cur == "USD" else (lambda v: f"{v:g} {cur}")
    rows = []
    for row in cost["table"]:
        if not isinstance(row, dict):
            continue
        price = money(float(row.get("value") or 0))
        if row.get("times"):
            price += f" × {str(row['times']).split('.', 1)[-1]}"
            if row.get("times_min") is not None:
                price += f" (from {row['times_min']})"
        when = " · ".join(f"{k.split('.', 1)[-1]}={v}" for k, v in (row.get("when") or {}).items())
        rows.append({"when": when or "any request", "price": price})
    fb = cost.get("fallback") or {}
    if isinstance(fb, dict) and fb.get("value") is not None:
        rows.append({"when": "fallback (ceiling)", "price": money(float(fb["value"]))})
    if cost.get("settle", "table") == "usage":
        usage = cost.get("usage") or {}
        reported = (", ".join(str(t.get("path")) for t in usage["terms"]) + " at their rates"
                    if usage.get("terms") else usage.get("path", "usage"))
        settle = (f"usage: the matched row is reserved; the provider's reported {reported} is what you pay, "
                  "which can exceed the reserve when the provider applies a minimum charge")
    else:
        settle = "table: the matched row is reserved at submission and charged when the task succeeds"
    return {"price_table": rows, "settle": settle}


def async_view(desc) -> dict | None:
    """How an async call is followed: the descriptor `--await` executes, for polling by hand."""
    if not isinstance(desc, dict) or not desc:
        return None
    poll, status, result = desc.get("poll") or {}, desc.get("status") or {}, desc.get("result") or {}
    every = f"every ~{desc.get('interval', 10)} s"
    if poll.get("endpoint"):
        param = poll.get("param") or {}
        how = (f"--data '{{\"{param.get('name')}\": \"<task id>\"}}'" if param.get("in") == "body"
               else f"-p {param.get('name')}=<task id>")
        poll_how = f"treg call {poll['endpoint']} {how}, {every}"
    elif poll.get("url_from"):
        poll_how = f"the URL in response field {poll['url_from']} (hosts: {', '.join(poll.get('url_hosts') or [])}), {every}"
    else:
        poll_how = None
    if result.get("path"):
        result_how = f"response field {result['path']}"
    elif result.get("fetch"):
        fp = result.get("fetch_param") or {}
        result_how = f"treg call {result['fetch']} -p {fp.get('name')}=<{fp.get('value_from')} from the finished task>"
    else:
        result_how = None
    return {"returns": "at once; the result arrives later (`treg call … --await` follows it for you)",
            "task_id": f"response field {desc.get('id_from')}", "poll": poll_how,
            "done_when": f"{status.get('path')} is one of {status.get('success')}",
            "failed_when": f"{status.get('failure')} (a failed task refunds the hold)",
            "result": result_how,
            "lifetime": f"{result['ttl_note']}; download promptly, treg never stores media" if result.get("ttl_note") else None}


def overflow_price(e: dict) -> str | None:
    usd = e.get("overflow_price_usd")
    return None if usd is None else f"${usd:g}/{e.get('overflow_price_unit') or 'call'}"


def priced_routed_ids(body: dict) -> list[str]:
    """The routed ids whose price one `catalog get` answer may show."""
    e = body["endpoint"]
    if e.get("kind") == "routed":
        return [e["id"]]
    return [s["id"] for s in body.get("siblings") or () if s.get("kind") == "routed"]


def endpoint_prices(body: dict, arms: Mapping[str, str], routed_costs: Mapping[str, Mapping] | None, *,
                    limit: int | None,
                    pinned: Callable[[str | None], str | None] = lambda _: None) -> price_arms.Prices:
    """How the prices of one `catalog get` answer read for this caller, from each price it shows: its
    own, the overflow one, and those of its routes or of the job's other providers. A routed id's list
    price shows only beside its daily free calls."""
    e, routing = body["endpoint"], body.get("routing") or {}
    if routing.get("plan"):
        routes, not_routed = _routed_rows(routing["plan"], routing.get("also") or [], limit)
        others = [(None, cost_usd(c.get("cost"))) for c in (*routes, *not_routed)]
    else:
        rows, _ = _compared(e, body, limit, pinned(e.get("capability")))
        others = [(x["id"], cost_usd(x.get("cost"))) for x in rows[1:]]
    own = cost_usd(e.get("cost")) if e.get("kind") != "routed" or e.get("daily_free") else None
    return price_arms.prices(arms, [(e["id"], own), (None, overflow_price(e)), *others], routed_costs)


def _compared(e: dict, body: dict, limit: int | None, pin: str | None) -> tuple[list[dict], list[dict]]:
    """The rows `compare` shows, `e` first, and every other provider of the job the team may use."""
    others = [s for s in body.get("siblings") or [] if not pin or s["provider"] == pin]
    if not body.get("siblings_ranked"):
        others.sort(key=compare_rank)  # Older servers send the rows in ID order.
    # The routed id rides second, under any limit: it is the other way to do this job.
    routed = [s for s in others if s.get("kind") == "routed"]
    return ([e, *routed, *(s for s in others if s.get("kind") != "routed")][:max(limit or 10, 1 + len(routed))],
            others)


def _routed_rows(plan: list, also: list, limit: int | None) -> tuple[list, list]:
    return plan[:limit or ROUTES_SHOWN], also[:max(0, (limit or 0) - len(plan))]


class MoreProviders(NamedTuple):
    limit: int
    also: bool
    what: str


def more_providers(routing: Mapping | None, limit: int | None) -> MoreProviders | None:
    """The `limit` that lists every provider of a routed id, and which ones it adds; `also` when the
    page already lists every provider it routes to. None when the page lists them all."""
    routing = routing or {}
    plan, also = routing.get("plan") or [], routing.get("also") or []
    routes, not_routed = _routed_rows(plan, also, limit)
    total = len(plan) + len(also)
    if not plan or total == len(routes) + len(not_routed):
        return None
    if len(routes) == len(plan):
        return MoreProviders(total, True, f"the {len(also)} it does not route to")
    return MoreProviders(total, False, f"all {len(plan)} it routes to" + (f", and {len(also)} it does not" if also else ""))


def routed_providers_truncated(routing: Mapping | None, limit: int | None) -> bool | None:
    """Whether the routed view offers to list more providers with `--limit`."""
    plan = (routing or {}).get("plan")
    if not isinstance(plan, list) or not plan:
        return None
    return more_providers(routing, limit) is not None


def compare_view(e: dict, body: dict, limit: int | None, pinned: Callable[[str | None], str | None],
                 shown: price_arms.Prices = price_arms.CONTROL) -> dict:
    """The other ways to do this job. A routed id gets the first `ROUTES_SHOWN` of its plan, or on
    request `limit` providers: its plan, then the ones it does not route to. Any other id gets the
    job's providers, itself first, then the alternatives in the server's order, up to `limit`."""
    routing = body.get("routing") or {}
    if routing.get("plan"):
        plan = [{"id": c["endpoint_id"], "price": plan_price(c, shown),
                 "skipped": c.get("skipped") or ("exhausted" if c.get("exhausted") else None)}
                for c in routing["plan"]]
        also = [{"id": a["endpoint_id"], "price": plan_price(a, shown)}
                for a in routing.get("also") or []]
        shown_rows, not_routed = _routed_rows(plan, also, limit)
        lead = (f"first {len(shown_rows)} of the {len(plan)} it routes to" if len(shown_rows) < len(plan)
                else f"the {len(plan)} it routes to")
        notes = [f"{lead}, in base order; a route rule may reorder a call by its input", ROUTE_DIRECT_NOTE]
        if any("~$" in (row["price"] or "") for row in shown_rows):
            notes.append("~$/call is one call at the default size")
        return {"routes_note": "; ".join(notes),
                "routes": toon.table(shown_rows, ROUTE_FIELDS),
                "not_routed": toon.table(not_routed, ("id", "price")) or None}
    if not body.get("siblings"):
        return {"compare": f"no other provider does {e['capability']}"} if e.get("capability") else {}
    pin = pinned(e.get("capability"))
    rows, others = _compared(e, body, limit, pin)
    routed = [s for s in others if s.get("kind") == "routed"]
    return {"compare_total": len(others) + 1 if len(others) + 1 > len(rows) else None,
            "routed": f"{routed[0]['id']} {ROUTED_NOTE}" if routed else None,
            "compare_note": COMPARE_NOTE, "compare": compare_rows(rows, shown),
            "pinned": pinned_note(pin, e.get("capability"))}


def endpoint_price(body: dict, shown: price_arms.Prices = price_arms.CONTROL) -> str:
    """`catalog get`'s price line."""
    e = body["endpoint"]
    cost = e.get("cost") or {}
    if e.get("kind") == "routed":
        return shown.routed_text(e["id"]) or routed_price(body)
    return shown.text(cost_usd(cost)) if cost else "not priced"


def routed_price(body: dict) -> str:
    plan = (body.get("routing") or {}).get("plan") or []
    usd = [u for row in plan if isinstance(u := (row.get("cost") or {}).get("usd", row.get("usd")), (int, float))]
    if usd and not max(usd):
        trial = any((row.get("cost") or {}).get("trial_calls_per_team_day") for row in plan)
        return "free trial, limited per provider per day" if trial else "free"
    return f"variable, ${min(usd):.3g}–${max(usd):.3g} per hit" if usd else "variable"


def plan_price(row: dict, shown: price_arms.Prices = price_arms.CONTROL) -> str | None:
    """The unit price, then what one call at the default size costs when that is another number;
    that one stays per call, as the route cap is."""
    cost, usd = row.get("cost"), row.get("usd")
    if not cost:
        return usd_or_none(usd)
    unit = shown.text(cost_usd(cost))
    quoted = cost.get("display_usd", cost.get("usd"))
    if usd is None or quoted is None or cost.get("varies") or f"{usd:.3g}" == f"{quoted:.3g}":
        return unit
    return f"{unit} (~${usd:.3g}/call)"


def compare_rows(endpoints: list[dict], shown: price_arms.Prices = price_arms.CONTROL) -> list[dict]:
    rows = []
    for x in endpoints:
        obs = x.get("observed") or {}
        rows.append({"id": x["id"], "price": shown.row_price(x["id"], cost_usd(x.get("cost"))),
                     "answered": pct(obs.get("ok_rate")), "calls": calls_label(obs.get("samples")),
                     "found": pct(obs.get("hit_rate")), "typical_time": duration(obs.get("p50_ms")),
                     "last_ok_days": obs.get("last_ok_days"), "verified": x.get("verified")})
    return toon.table(rows, COMPARE_FIELDS)


def pinned_note(pinned: str | None, job_id: str | None) -> str | None:
    return f"your team pins this job to {pinned}; other providers are refused (admin: treg org unpin {job_id})" \
        if pinned else None


def compare_rank(s: dict) -> tuple:
    """Measured before unmeasured; then the higher success rate, to the percent; then the lower
    price, a varying one after every known price."""
    rate = (s.get("observed") or {}).get("ok_rate")
    cost = s.get("cost") or {}
    usd = cost.get("usd")
    known = isinstance(usd, (int, float)) and not cost.get("varies")
    return (rate is None, -round(rate or 0, 2), usd if known else float("inf"))


def tool_request(capability: str) -> str:
    """`treg catalog request`, once the request is logged."""
    return (f'logged: "{capability}"\n'
            "requests steer which provider gets added next - the most-asked-for tools land first\n")
