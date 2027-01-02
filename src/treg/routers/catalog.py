"""Open endpoint-Catalog JSON routes."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from .. import analytics, audit, call_variant, client_ip, client_notice, oauth_providers
from sqlalchemy.ext.asyncio import AsyncSession

from ..application import agent_payments
from ..application import catalog_find as find
from ..application import daily_free
from ..application import discovery_events
from ..application import output_experiments
from ..application import feedback as feedback_app
from ..application import legacy_cli
from ..application import public_skills
from ..application import skill_suggestion
from ..application import view_context
from ..application.call import route_rules as route_rules_app
from ..application.catalog_reader import CatalogReader
from ..client_identity import _norm_client
from ..config import get_settings
from ..infra.db import get_session
from ..domain.capacity.routes_view import view as overflow_routes_view
from ..domain.catalog import grants
from ..domain.catalog import pricing
from ..domain.catalog import store as catalog_store
from ..domain.catalog import stats as endpoint_stats
from ..domain.catalog import unknown_id
from ..domain.catalog.routing.contracts import Contract
from . import view
from .views import account as account_views
from .views import catalog as catalog_views
from .views import prices as price_arms
from .views import toon


app = APIRouter()
public_router = app

# What you can DO once connected. /providers.json answers "how do I connect Moz?"; these answer "and then what can I
# call?" — platform-grouped operations with cost, verification date and captured example responses.
# Open like /providers.json: the data is curated public documentation, no org's anything is in it.
# See docs/context/architecture/catalog.md.
def _provider_display(service: str) -> str:
    p = oauth_providers.get(service)
    return p.display_name if p else service


def _run_hint(ep: dict, variant: str = "") -> str:
    return f"{catalog_store.call_template(ep, variant)}   # run it — {catalog_store.provider_auth_hint(ep)}"


def _with_sponsored_template(ep: dict, offer: dict) -> dict:
    if not daily_free.available_now(offer):
        return offer
    return offer | {"call_template": catalog_store.call_template(ep, call_variant.SPONSORED)}


def _platform_rows() -> list[dict]:
    """The platform shelves, busiest first — one builder shared by the JSON route below and the
    server-rendered /catalog page, so the two can never disagree about what is on the shelf."""
    cat = catalog_store.load()
    rows = []
    for slug, plat in cat.platforms.items():
        # The census counts the BROWSE surface only: account/utility ("management") endpoints are
        # real inventory but they are not what a marketplace tile advertises, so they never inflate
        # the endpoint/capability/verified counts or the "from …" price. They still ship in the
        # platform-detail list (with `kind` set) — see catalog_platform's ?include_hidden. Routed
        # rows are out too (`browsable`): they double-count their children and are treg's, not a vendor's.
        eps = [e for e in cat.for_platform(slug) if catalog_store.browsable(e)]
        if not eps:  # a taxonomy entry no provider implements (or only plumbing) is grid noise
            continue
        rows.append({
            "slug": slug,
            "label": plat["label"],
            "category": plat["category"],
            "featured": plat.get("featured"),  # rank within its category's Featured shelf; null = not featured
            "summary": plat.get("summary", ""),
            # cheapest priced endpoint, for the card's "from …" corner. Ordering compares the
            # server-computed USD figure, so CNY rows and provider-credit rows sort against dollar
            # rows honestly; the ORIGINAL value+currency rides along for display.
            # cheapest PAID option — zero-cost utility routes (rate-card freebies) would otherwise
            # advertise a misleading "from $0"; genuinely free own-account access is signaled by the
            # UI separately when a platform has only free endpoints (price_from stays null).
            "price_from": min(
                (c for e in eps if (c := cat.cost_view(e.get("cost"), e.get("provider"))) and c["usd"]),
                key=lambda c: c["usd"],
                default=None,
            ),
            "capabilities": len({e["capability"] for e in eps if e["capability"]}),
            "endpoints": len(eps),
            "verified": len([e for e in eps if e["verified"]]),
            "providers": sorted({e["provider"] for e in eps}),
        })
    rows.sort(key=lambda r: (-r["endpoints"], r["slug"]))
    return rows


def _platforms_payload() -> dict:
    """The `/catalog/platforms` body. Public catalog pages embed the same dict in their HTML, so the
    app's first render already has the shelves instead of fetching them after boot."""
    rows = _platform_rows()
    names = {s: _provider_display(s) for s in sorted({s for r in rows for s in r["providers"]})}
    counts = _provider_counts(catalog_store.load())
    return {"platforms": rows, "providers": names, "provider_counts": counts,
            "total_endpoints": sum(counts.values()), "generated_from": "catalog"}


def _provider_counts(cat: catalog_store.Catalog) -> dict[str, int]:
    """What each `catalog:<provider>` grant opens now: account and utility tools and treg's own
    routed ones too, unlike the shelves above."""
    paused = catalog_store.paused_providers()
    counts = Counter(ep["provider"] for ep in cat.endpoints
                     if not ep.get("status") and ep["provider"] not in paused
                     and (ep["kind"] != "routed" or catalog_store.routed_live(ep, cat)))
    return dict(sorted(counts.items()))


def _endpoint_observation_reader(request: Request) -> endpoint_stats.EndpointObservationReader:
    return request.app.state.endpoint_observation_reader


def _pricing_body(cat: catalog_store.Catalog) -> bytes:
    logos = Path(__file__).resolve().parents[1] / "web" / "logos"
    provider_icons = {p.stem for p in logos.glob("*.svg")}
    platform_icons = {p.stem for p in (logos / "platforms").glob("*.svg")}
    providers: dict[str, dict] = {}
    platforms: dict[str, dict] = {}
    groups: dict[tuple[str | None, str], dict] = {}
    routes = {ep["capability"]: ep for ep in cat.endpoints
              if ep["kind"] == "routed" and not ep.get("status") and not catalog_store.paused(ep)
              and catalog_store.routed_live(ep, cat)} if catalog_store.routed_discovery_on() else {}
    for ep in cat.endpoints:
        if ep.get("status") or not catalog_store.browsable(ep) or catalog_store.paused(ep):
            continue
        provider = ep["provider"]
        if provider not in providers:
            providers[provider] = {"name": _provider_display(provider), "logo": provider in provider_icons}
        cap = ep.get("capability")
        route = routes.get(cap)
        slug = (route or ep)["platform"]
        platform = cat.platforms[slug]
        platforms[slug] = {"label": platform["label"], "category": platform["category"],
                           "logo": slug in platform_icons}
        key = (cap, cap or ep["id"])
        if key not in groups:
            groups[key] = {"capability": cap, "name": cat.capabilities.get(cap) or ep["name"],
                           "platform": slug, "route_id": route["id"] if route else None, "endpoints": []}
        cost = cat.cost_view(ep.get("cost"), provider)
        groups[key]["endpoints"].append({
            "id": ep["id"], "name": ep["name"], "provider": provider,
            "routed": bool(route and ep["id"] in route["routed_children"]),
            "price": pricing.unit_price(cost, cat.platform_eligible(ep)),
        })
    return json.dumps({"currency": "USD", "providers": providers, "platforms": platforms,
                       "groups": list(groups.values())}, separators=(",", ":"), ensure_ascii=False).encode()


_price_cache: tuple[catalog_store.Catalog, frozenset[str], bool, bytes, str] | None = None
_price_lock = Lock()


@app.get("/catalog/pricing")
def catalog_pricing(request: Request) -> Response:
    """Public provider rates in USD, grouped by capability. Each ungrouped tool has its own row.
    Estimated unit prices can differ from final charges. Rates exclude team allowances and discounts."""
    global _price_cache
    with _price_lock:
        cat = catalog_store.load()
        paused, discovery = catalog_store.paused_providers(), catalog_store.routed_discovery_on()
        cache = _price_cache
        if cache is None or cache[0] is not cat or cache[1:3] != (paused, discovery):
            body = _pricing_body(cat)
            tag = f'W/"{hashlib.sha256(body).hexdigest()}"'
            cache = _price_cache = (cat, paused, discovery, body, tag)
    body, tag = cache[3:]
    headers = {"Cache-Control": "public, max-age=60, s-maxage=300", "ETag": tag}
    if tag in (value.strip() for value in request.headers.get("if-none-match", "").split(",")):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@app.get("/catalog/platforms")
async def catalog_platforms() -> dict:
    """Open: the platform shelves of the endpoint catalog, busiest first, and the display name of
    every vendor on them (the /search page's pile is one tile per vendor)."""
    return _platforms_payload()


@app.get("/catalog/platforms/{slug}")
async def catalog_platform(request: Request, response: Response, slug: str, include_hidden: int = 0,
                           observations: endpoint_stats.EndpointObservationReader = Depends(
                               _endpoint_observation_reader),
                           db: AsyncSession = Depends(get_session)) -> dict:
    """Open: one platform's operations, grouped by capability so the same job across providers sits
    on one row — that grouping is what makes comparison (and a future failover router) possible.

    By default the account/utility ("management") endpoints are dropped from every shape below — the
    browse view is data + action. `?include_hidden=1` returns the whole surface (each endpoint still
    carries `kind`, so a client can file the plumbing behind an expander); `hidden_count` always
    reports how many were set aside so a caller can label that expander without a second request.
    Each endpoint carries `observed`, what its served calls say, its call counts as lower bounds
    (`stats.CALL_BANDS`), and a called one `usage_rank`, its place by calls on this platform, so the
    shelf can lead with what agents actually use. A row the caller may call with `:free` carries `daily_free`, with the
    paste-ready `:free` line while available; its numbers make the answer the reader's own,
    never kept by a shared cache, and without them it is the same for every reader."""
    from .sponsored import callers_of   # sponsored imports call, which imports this module

    answer = await platform_answer(slug, include_hidden, observations)
    rows = [e for cap in answer["capabilities"] for e in cap["endpoints"]] + answer["extended"]
    offered, private = await _offers(_reader(request), db, [e["id"] for e in rows], callers_of(request.app))
    cat = catalog_store.load()
    for row in rows:
        if (offer := offered.rows.get(row["id"])) is not None:
            row["daily_free"] = _with_sponsored_template(cat.by_id[row["id"]], offer)
    if private:
        _private(response)
    return answer


async def platform_answer(slug: str, include_hidden: int = 0,
                          observations: endpoint_stats.EndpointObservationReader | None = None) -> dict:
    """`/catalog/platforms/{slug}`'s answer before `daily_free`, the same for every reader: the
    server-rendered platform page reads it directly. `observations=None` leaves `observed` out."""
    cat = catalog_store.load()
    eps = cat.for_platform(slug)
    if not eps:
        raise HTTPException(status_code=404, detail=f"unknown platform {slug!r}")
    hidden_count = len([e for e in eps if e["kind"] in catalog_store.HIDDEN_KINDS])
    if not include_hidden:
        eps = [e for e in eps if e["kind"] not in catalog_store.HIDDEN_KINDS]
    # The BROWSE view steers too — it sorts the routed parent to the top of its capability group —
    # so it honours the same switch as search. Otherwise a deployment with routed discovery off
    # would hide the row in search and still lead with it one click later.
    if not catalog_store.routed_discovery_on():
        eps = [e for e in eps if e.get("kind") != "routed"]
    grouped: dict[str, list[dict]] = {}
    extended: list[dict] = []
    pairs: list[tuple[dict, dict]] = []
    verdicts = await _verdicts_or_empty()
    stats = await _observed_or_empty(observations, [ep["id"] for ep in eps]) if observations else {}
    ranks = endpoint_stats.usage_ranks(stats)
    for ep in eps:
        view = _with_reviews(catalog_store.endpoint_view(ep, _provider_display(ep["provider"]), cat), verdicts)
        if ep["id"] in stats:
            view["observed"] = endpoint_stats.banded(stats[ep["id"]])
        if ep["id"] in ranks:
            view["usage_rank"] = ranks[ep["id"]]
        pairs.append((ep, view))
        if ep["capability"]:
            grouped.setdefault(ep["capability"], []).append(view)
        else:
            extended.append(view)
    for views in grouped.values():
        # routed parent first, then core before mapped-extended, verified before not — same
        # convention as search ranking
        views.sort(key=lambda v: (v.get("kind") != "routed", v["tier"] != "core", not v["verified"], v["id"]))
    return {
        "platform": {"slug": slug,
                     "label": cat.platforms.get(slug, {}).get("label", slug),
                     "category": cat.platforms.get(slug, {}).get("category", "Other")},
        # The capability grouping `treg catalog` renders. The dashboard reads `domains` below, but
        # this is the shape the CLI has been written against since the catalog shipped, and the same
        # endpoints appear in both — a client picks the axis it wants, neither is a subset.
        "capabilities": [
            {"id": cap, "description": cat.capabilities.get(cap, ""), "endpoints": grouped[cap]}
            for cap in sorted(grouped)
        ],
        "extended": extended,
        # account/utility endpoints set aside — how many, so the page can label its expander. When
        # ?include_hidden=1 they are already folded into the shapes above (tagged by `kind`).
        "hidden_count": hidden_count,
        # The ledger the platform page renders: sections by subject, ordered and merged server-side
        # so every client shows the same page (see `catalog_store.domain_rows`). A row that is a
        # compared capability (`Catalog.compared`) carries `compare`, its URL key.
        "domains": _mark_compared(catalog_store.domain_rows(pairs, cat.capabilities, cat.capability_titles), slug, cat),
        # Provider-wide facts (limits, pricing page, docs), once per provider rather than copied onto
        # every row — an expanded endpoint needs them and shouldn't cost a second request.
        "providers": {
            service: {"service": service, "display_name": _provider_display(service),
                      **cat.provider_meta.get(service, {}),
                      "auth_kind": getattr(oauth_providers.get(service), "auth_kind", None),
                      # whether this server serves the provider's keyless rows (its allow-list)
                      "enabled": get_settings().platform_provider_enabled(service),
                      "metered": bool(getattr(oauth_providers.get(service), "platform_billed", False)
                                      and service in get_settings().oauth_billed_set)}
            for service in sorted({ep["provider"] for ep in eps})
        },
    }


def _mark_compared(domains: list[dict], slug: str, cat) -> list[dict]:
    compared = cat.compared()
    for sec in domains:
        for row in sec["rows"]:
            if row["kind"] == "merged" and (slug, row["capability"]) in compared:
                row["compare"] = catalog_store.capability_key(slug, row["capability"])
    return domains


@app.get("/catalog/providers/{service}")
async def catalog_provider(service: str) -> dict:
    """Open: every tool one provider serves, filed by platform. A tool that is one of several
    providers doing the same capability on its platform (`Catalog.compared`) carries `compare`: the capability, its
    URL key and how many providers do it, so a page listing a provider's tools can link to the
    comparison. Plumbing is listed, tagged by `kind`."""
    cat = catalog_store.load()
    eps = [e for e in cat.for_provider(service) if e.get("kind") != "routed"]
    if not eps:
        raise HTTPException(status_code=404, detail=f"unknown provider {service!r}")
    verdicts = await _verdicts_or_empty()
    display = _provider_display(service)
    shelves: dict[str, list[dict]] = {}
    compared = cat.compared()
    for ep in eps:
        view = _with_reviews(catalog_store.endpoint_view(ep, display, cat), verdicts)
        cap, plat = ep.get("capability"), ep["platform"]
        if catalog_store.browsable(ep) and (plat, cap) in compared:
            view["compare"] = {"capability": cap, "key": catalog_store.capability_key(plat, cap),
                               "providers": len(compared[(plat, cap)]), "description": cat.capabilities.get(cap, "")}
        shelves.setdefault(plat, []).append(view)
    return {
        "provider": {"service": service, "display_name": display, **cat.provider_meta.get(service, {}),
                     # the dashboard's provider page reads a public provider from here: it is not in
                     # the Connect listing (there is nothing to connect)
                     **({"auth_kind": "public", "summary": reg.summary or "", "docs_url": reg.docs_url or "",
                         "enabled": get_settings().platform_provider_enabled(service)}
                        if (reg := oauth_providers.get(service)) is not None and reg.auth_kind == "public"
                        else {})},
        "platforms": [
            {"slug": slug, "label": cat.platforms.get(slug, {}).get("label", slug),
             "tools": sorted(tools, key=lambda v: (v["kind"] in catalog_store.HIDDEN_KINDS, v["name"] or v["summary"] or v["id"]))}
            for slug, tools in sorted(shelves.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ],
    }


def _quote_skip(ep: dict, cat) -> str | None:
    """Why the router would not call this child on treg's key, in `route.py`'s words; None if it would."""
    from ..application.call.resolve import _anonymous_refusal, anonymous_served
    if catalog_store.paused(ep):
        return f"{ep['provider']} is paused on this deployment"
    if anonymous_served(ep) is not None:  # the keyless tier: free, no key on this deployment needed
        return None
    if (ep.get("platform_auth") == "anonymous"  # a public provider's row not served here: its true reason
            and getattr(oauth_providers.get(ep["provider"]), "auth_kind", "") == "public"):
        return f"{ep['provider']} {_anonymous_refusal(ep, None)}"
    if not cat.platform_eligible(ep):
        return "not platform-eligible and no own key"
    if not get_settings().platform_key_for(ep["provider"]):
        return f"no {ep['provider']} key on this deployment and no own key"
    return None


def _job_options(contract: Contract | None) -> dict[str, str]:
    """The route options only some jobs have, each in the words every surface shows."""
    if contract is None:
        return {}
    out = {}
    if contract.complete:
        out["X-Treg-Route-Complete"] = (
            f"1 = keep going until an answer has {', '.join(contract.complete)}, each try at its own price; "
            "the fullest answer wins if none does")
    if check := contract.check:
        strict = (f"strict = check the {check.field} and never return one the check calls {' or '.join(check.reject)}; "
                  if check.reject else "")
        named = ""
        if by_name := contract.check_name:
            named = (f" name = look past a {by_name.field} on record under another person's name"
                     + (f"; send full_name too, or {by_name.name_from} looks it up at its own price."
                        if by_name.name_from else "."))
        out["X-Treg-Route-Verify"] = (
            f"{strict}true = check it and report _treg.verification.verdict. Each check ({check.endpoint}) and "
            f"each further find has its own price.{named}"
            + (f" Where Pro runs its own stricter {check.field} check, true keeps it." if check.accept else ""))
    if contract.ad_hashes:
        out["X-Treg-Route-Ad-Hashes"] = (f"true = add the {contract.ad_hashes}'s LinkedIn, Meta and Google "
                                         "audience-upload hashes as _treg.ad_hashes, free")
    if contract.advice_domain_mismatch:
        out["X-Treg-Route-Domain-Match"] = (
            "strict = keep looking when the email is not at the domain you sent (up to 2 more such finds, each at "
            "its own price); an off-domain email comes back only when nothing on-domain turns up")
    if contract.confirm:
        out["X-Treg-Route-Confirm"] = (f"true = keep looking until a second provider returns the same "
                                       f"{contract.confirm}, each try at its own price; _treg.confirmation says "
                                       "whether one did")
    if contract.verdict_decisive:
        out["X-Treg-Route-Decisive"] = (
            f"true = when the verdict is not {' or '.join(contract.verdict_decisive)}, ask up to 2 more providers, "
            "each at its own price; _treg.decision says whether one decided")
    return out


def _route_max_cost(contract) -> float:
    """The ceiling a routed call gets without `X-Treg-Route-Max-Cost`, as `route.py` applies it."""
    from ..application.call.route import DEFAULT_MAX_COST_MICRO
    return (contract.default_max_cost_usd if contract and contract.default_max_cost_usd
            else DEFAULT_MAX_COST_MICRO / 1_000_000)


def _plan_row(c, cat) -> dict:
    """One quote line for picking a child or setting a ceiling. Rates and latency appear only
    when measured. `cost` says per what the child bills, so a per-success one reads as billing no miss."""
    row = {"endpoint_id": c.endpoint["id"], "accepts": [list(v) for v in c.adapter.accepts],
           "usd": (c.price_micro / 1_000_000) if c.price_micro is not None else None,
           "cost": catalog_store.quote_cost(catalog_store.cost_row(c.endpoint, cat))}
    if c.hit_rate is not None:
        row["hit_rate"] = c.hit_rate
        row["usd_per_hit"] = c.expected_cost_per_hit / 1_000_000
    if c.ok_rate is not None:
        row["works"] = c.ok_rate
    if c.p50_ms is not None:
        row["p50_ms"] = c.p50_ms
    if c.exhausted:
        row["exhausted"] = True
    return row



async def _overflow_disclosure(ep: dict, cat) -> dict:
    """What a platform-eligible endpoint bills when treg's own account is out and the deployment's
    overflow relay serves it instead: the enabled route's aggregator price, on the row, so a "free"
    endpoint is never silently a paid one. Same admission facts as the call path (`application.call.
    overflow`: mode on, a key for the aggregator, an enabled route, Orthogonal first) minus the
    per-process health marks, which change by the minute and are not a price. Empty when the
    deployment cannot relay this endpoint at all; the route view is a 60 s in-process copy."""
    settings = get_settings()
    if settings.overflow_mode != "on" or not cat.platform_eligible(ep):
        return {}
    try:
        await overflow_routes_view.load()
    except Exception:
        logging.getLogger("treg.catalog").warning("overflow routes unavailable", exc_info=True)
        return {}
    for route in overflow_routes_view.for_endpoint(ep["id"]):
        if not settings.overflow_key_for(route.aggregator) or route.agg_price_micro is None:
            continue
        return {"overflow_price_usd": route.agg_price_micro / 1_000_000,
                "overflow_price_unit": route.agg_unit or "call",
                "overflow_via": route.aggregator}
    return {}


async def _observed_or_empty(
    reader: endpoint_stats.EndpointObservationReader, endpoint_ids: list[str],
) -> endpoint_stats.ObservationSnapshot:
    """What the served calls say about these endpoints — or `{}` if that query is unavailable.

    Telemetry must never take the catalog down: the catalog answers signed-out readers and is the
    step every agent starts from, while these numbers are an enrichment on top of it.
    """
    try:
        return await reader.get_many(endpoint_ids)
    except Exception:
        logging.getLogger("treg.catalog").warning("endpoint stats unavailable", exc_info=True)
        return {}


async def _routed_costs(request: Request, arms: output_experiments.Arms,
                        endpoint_ids: list[str]) -> endpoint_stats.RoutedCostSnapshot:
    """The routed costs a price arm shows, from the cache only, or `{}` when no arm shows them or
    they are unavailable."""
    if not endpoint_ids or not price_arms.wants_routed_costs(arms):
        return {}
    try:
        return await _endpoint_observation_reader(request).routed_costs(endpoint_ids)
    except Exception:
        logging.getLogger("treg.catalog").warning("routed costs unavailable", exc_info=True)
        return {}


def _observation_pending(reader: endpoint_stats.EndpointObservationReader, endpoint_ids: list[str]) -> bool:
    try:
        return reader.pending(endpoint_ids)
    except Exception:  # noqa: BLE001 - an enrichment hint, like the numbers themselves
        return False


def _with_reviews(view: dict, verdicts: dict[str, dict]) -> dict:
    """What agents said after using this endpoint's result (`domain.feedback.verdicts`), on the
    views that carry it: absent until enough teams have rated it."""
    if view.get("id") in verdicts:
        view["reviews"] = verdicts[view["id"]]
    return view


async def _verdicts_or_empty() -> dict[str, dict]:
    """What agents said after using each endpoint's result — or `{}`, for the same reason as
    `_observed_or_empty`: an enrichment must never take the catalog down."""
    try:
        return await feedback_app.endpoint_verdicts()
    except Exception:
        logging.getLogger("treg.catalog").warning("endpoint verdicts unavailable", exc_info=True)
        return {}


def _wallet(ep: dict) -> dict:
    """Whether a caller with no treg account can pay for this tool with a wallet, while agent
    payments are on (docs/context/architecture/agent-payments.md)."""
    view = agent_payments.wallet_view(ep)
    return {"wallet": view} if view is not None else {}


def _from_cli(request: Request) -> bool:
    """A request from either treg CLI, which names its version on every request."""
    return bool(request.headers.get("x-treg-client-version"))


def _arms(request: Request) -> output_experiments.Arms:
    """The caller's output experiment arms, dealt once per request so the route, its event and its
    view read the same ones. Only a request for the rendered view is dealt (the binary CLI asks for
    it on every catalog page): the Python CLI renders its own text, so it stays in no factor."""
    if (arms := getattr(request.state, "output_arms", None)) is None:
        arms = (output_experiments.arms(_reader(request).credential) if view.wants_view(request.scope)
                else output_experiments.CONTROL)
        request.state.output_arms = arms
    return arms


def _cli_asker(request: Request, who_reads: CatalogReader, team: str | None) -> discovery_events.Asker:
    """The CLI caller as the discovery events name it. The team only where the request already
    holds it (the search's identity, a team-pinned token, a caller the sponsored cache kept): telemetry
    never reads for it."""
    from .sponsored import already_known, callers_of   # sponsored imports call, which imports this module

    kind, pinned = discovery_events.auth_kind(who_reads.credential)
    team = team or pinned
    if not team and (known := already_known(who_reads, callers_of(request.app))) is not None:
        team = known[0].org.slug
    return discovery_events.Asker(source="cli", auth_kind=kind, team=team,
                                  session=request.headers.get("x-treg-session"), arms=_arms(request))


def _cli_search_event(request: Request, who_reads: CatalogReader, out: dict | None, meta: dict, *,
                      started: float, q: str, sort: str, added_within_days: int | None, free: bool,
                      outcome: str) -> None:
    if not (analytics.enabled() and _from_cli(request)):
        return
    try:
        rows = (out or {}).get("results") or []
        props = discovery_events.search_properties(
            outcome=outcome, search_id=meta.get("search_id"), started=started, query=q, body=out,
            rows=discovery_events.shown_rows(rows, catalog_store.load(), id_key="id"),
            total_matches=out.get("total") if out else None,
            verdict=out.get("verdict") if out else None, sort=sort or None, added_within_days=added_within_days,
            free_only=free, daily_free_unsupported=bool((out or {}).get("daily_free_unsupported")),
            judge_ms=meta.get("judge_ms"), judge_error=meta.get("judge_error"),
            baseline_empty=meta.get("baseline_empty"), found=meta.get("found"),
            suggested=meta.get("suggested"))
        asker = _cli_asker(request, who_reads, meta.get("team"))
        if outcome == "ok" and "routed_price_v2" in asker.arms:
            mode = request.headers.get("x-treg-catalog-output")
            props["catalog_output"] = mode if mode in ("json", "text") else "unknown"
            if mode == "text":
                request.state.price_search_event = (asker, props)
                return
        discovery_events.capture(discovery_events.SEARCH_EVENT, who_reads.credential, asker, props)
    except Exception:
        logging.getLogger("treg.catalog").warning("search event not captured", exc_info=True)


def _cli_get_event(request: Request, who_reads: CatalogReader, endpoint_id: str, body, status_code: int,
                   started: float) -> None:
    if not (analytics.enabled() and _from_cli(request)):
        return
    try:
        cat = catalog_store.load()
        base, variant = call_variant.read(endpoint_id)
        if status_code == 200:
            outcome = "ok"
        elif status_code == 404:
            outcome = "unknown"
        elif isinstance(body, dict) and body.get("error") == "provider_paused":
            outcome = "paused"
        else:
            outcome = "error"
        raw_ep = cat.by_id.get(base)
        limit = _limit(request)
        truncated = None
        if outcome == "ok" and view.is_rendered(request.scope) and isinstance(body, dict):
            truncated = catalog_views.routed_providers_truncated(body.get("routing"), limit)
        props = discovery_events.get_properties(
            outcome=outcome, status_code=status_code, body=body, started=started, cat=cat,
            raw_ep=raw_ep, variant=variant, requested_limit=limit, routed_providers_truncated=truncated,
            call_template_variant=(call_variant.SPONSORED if outcome == "ok" and raw_ep is not None
                                   and (catalog_views.calls_sponsored(body) or variant == call_variant.SPONSORED
                                        and daily_free.priced_at_zero(raw_ep)) else None))
        asker = _cli_asker(request, who_reads, None)
        discovery_events.capture(discovery_events.GET_EVENT, who_reads.credential, asker, props)
    except Exception:
        logging.getLogger("treg.catalog").warning("get event not captured", exc_info=True)


async def _refuse_legacy_cli_search(request: Request, who_reads: CatalogReader) -> None:
    from .sponsored import callers_of, remembered   # sponsored imports call, which imports this module

    if not (get_settings().cli_legacy_search_refusal_percent and client_notice.legacy_cli(request.headers)):
        return
    if (known := await remembered(who_reads, callers_of(request.app))) is None:
        return
    if await legacy_cli.refuses_search(
            known[0].user.email, known[0].org.slug, client=_norm_client(request.headers.get("x-treg-client", "")),
            version=request.headers.get("x-treg-client-version", "")[:64]):
        raise HTTPException(status_code=426, detail=client_notice.LEGACY_SEARCH_REFUSAL,
                            headers={"Cache-Control": "no-store", "X-Treg-Error": "1"})


@app.get("/catalog/search")
async def catalog_search(request: Request, response: Response, q: str = "", limit: int = 25,
                         added_within_days: int | None = None, sort: str = "", engine: str = "",
                         free: bool = False,
                         observations: endpoint_stats.EndpointObservationReader = Depends(
                             _endpoint_observation_reader),
                         db: AsyncSession = Depends(get_session)) -> dict:
    """Open: free-text search across the whole catalog — the DISCOVER half of the loop.

    An agent that knows what it wants ("tiktok comments") shouldn't have to guess which platform
    shelf hides it. Ranking is plain token matching (see `catalog_store.search`) so results are
    reproducible and explainable; equal scores — the common case, not the edge — then break on what
    treg has MEASURED and on price, so the cut stops being file order. `hints` carries the next
    command, since finding the endpoint is never the goal — inspecting or calling it is.

    `added_within_days` and `sort=newest` (catalog.md "`added`") list recently added tools, with or
    without words; absent, this route answers exactly as it did before them.

    `engine=agent` answers with the search an agent's `catalog_search` gets (the same use case, the
    judged answer where it runs, the same records), in this route's row shape: the CLI's search.
    Absent, the route is the plain keyword search it always was.

    The header `X-Treg-Task`, percent-encoded, may carry one sentence on the whole job, which an
    agent's search uses to pick the skill it names (`skill_suggestion.suggest`). A header, because a
    URL is written to access logs.

    `free` keeps only the tools a caller may try at no cost (`search_app.free_page`), with or
    without words. Whatever the page, a row the caller may call with `:free` carries `daily_free`
    (`daily_free.offers`)."""
    from .sponsored import callers_of   # sponsored imports call, which imports this module

    started, who_reads, meta = time.monotonic(), _reader(request), {}
    task = unquote(request.headers.get("x-treg-task", ""))
    await _refuse_legacy_cli_search(request, who_reads)
    try:
        async with skill_suggestion.suggesting(
                q, task, plain=engine == "agent" and not (free or sort or added_within_days),
                by_task=_arms(request).get("skill_pick") == "task",
                identify=lambda: _search_identity(who_reads), client_ip=client_ip.of(request)) as suggesting:
            out, private = await search_answer(who_reads, client_ip.of(request), q, limit, added_within_days, sort,
                                               engine, free, observations, db, callers_of(request.app), meta=meta,
                                               task=task)
            suggestion = await suggesting
    except HTTPException as exc:
        _cli_search_event(request, who_reads, None, meta, started=started, q=q, sort=sort,
                          added_within_days=added_within_days, free=free,
                          outcome="invalid_option" if exc.status_code == 400 else "error")
        raise
    if private or task:
        _private(response)
    meta["suggested"] = suggestion.properties()
    if suggestion.skill is not None and _arms(request).get("public_skill") != "hidden":
        out = {"skill": skill_card(suggestion.skill), **out}
    _cli_search_event(request, who_reads, out, meta, started=started, q=q, sort=sort,
                      added_within_days=added_within_days, free=free, outcome="ok" if out["results"] else "empty")
    token = request.headers.get("x-treg-token", "")
    if out["results"] and (row := client_notice.legacy_search_row(
            request.headers, token or client_ip.of(request),
            get_settings().cli_legacy_search_notice_percent)):
        out["results"].append(row)
    return out


async def search_answer(who_reads: CatalogReader, client_ip: str, q: str, limit: int,
                        added_within_days: int | None, sort: str, engine: str, free: bool,
                        observations: endpoint_stats.EndpointObservationReader, db: AsyncSession,
                        callers, *, meta: dict | None = None, task: str | None = None) -> tuple[dict, bool]:
    """`GET /catalog/search`'s answer for `who_reads` asking from `client_ip`, and whether it is
    that reader's own (`_private`). Raises the route's `HTTPException`. `meta`, when given, gets
    what the answer's event needs and the answer does not show (`_agent_search`)."""
    cat = catalog_store.load()
    limit = max(1, min(limit, 100))
    try:
        opts = catalog_store.added_options(added_within_days, sort)
    except catalog_store.AddedOptionError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    if free:
        # Asked before the page: what the team's capability pins refuse is not the caller's to try,
        # so it is left out of the ranking, the count and the cut alike.
        offered, private = await _offers(who_reads, db, daily_free.pooled_ids(), callers)
        if offered.unsupported:
            return {"query": q, "count": 0, "total": 0, "results": [], "daily_free_only": True,
                    "daily_free_unsupported": offered.unsupported,
                    "hints": [f"no daily free for this request: {offered.unsupported}"]}, private

        def only(ep: dict) -> bool:
            return ep["id"] in offered.rows
        out = (await _added_search(who_reads, q, limit, opts, cat, observations, db, only=only) if opts.active
               else await _free_search(q, limit, cat, observations, only))
        out["daily_free_only"] = True
    else:
        if opts.active:
            out = await _added_search(who_reads, q, limit, opts, cat, observations, db, only=None)
        elif engine == "agent" and q.strip():
            out = await _agent_search(who_reads, client_ip, q, limit, cat, observations,
                                      {} if meta is None else meta, task)
        else:
            out = await _keyword_search(who_reads, q, limit, cat, observations, db)
        offered, private = await _offers(who_reads, db, [r["id"] for r in out["results"] if r.get("kind") != "hub"],
                                         callers)
        _mark_routes(out["results"], cat)
        if offered.unsupported:
            return out, private
    for row in out["results"]:
        if row.get("kind") != "hub" and row["id"] in offered.rows:
            row["daily_free"] = offered.rows[row["id"]]
            if free and not daily_free.available_now(row["daily_free"]):
                row.pop("call_template", None)
    return out, private


def skill_card(skill: public_skills.Skill) -> dict:
    """A public skill as a search and `get` name it."""
    return {"id": skill.name, "title": skill.title, "summary": skill.summary,
            **({"price": skill.price} if skill.price else {}), "page": skill.page}


@app.get("/catalog/daily-free")
async def catalog_daily_free(request: Request, response: Response) -> dict:
    """The caller's team's calls left today over every pool (`daily_free.total`)."""
    from .sponsored import callers_of, remembered   # sponsored imports call, which imports this module

    _private(response)
    who_reads = _reader(request)
    return await daily_free.total(lambda: remembered(who_reads, callers_of(request.app)), who_reads)


@app.get("/catalog/skills")
async def catalog_skills() -> dict:
    """Open: the public skills this deployment lists, in the order its skill site shows them, and
    `page`, where that site shows them all. `prompt` is what a person pastes into their agent to run one."""
    return {"page": public_skills.shelf_url(),
            "skills": [skill_card(s) | {"price": s.price, "price_measured_on": s.price_measured_on,
                                        "category": s.category, "cover": s.cover, "prompt": s.prompt}
                       for s in public_skills.listed()]}


def _mark_routes(rows: list[dict], cat) -> None:
    """`route_default` and `route_variants` on each routed row whose rules make its variants differ
    (`route_rules.search_notes`). Not on a free page: a `:free` call runs the base rules."""
    notes: dict[str, dict] = {}
    for row in rows:
        ep = None if row.get("kind") == "hub" else cat.by_id.get(row["id"])
        if ep is None:
            continue
        if grants.is_reader(cat, ep["id"]):
            row["job_reader"] = True
        if ep.get("kind") != "routed" or not (cap := ep.get("capability")):
            continue
        if cap not in notes:
            notes[cap] = route_rules_app.search_notes(cap)
        row.update(notes[cap])


async def _offers(who_reads: CatalogReader, db: AsyncSession, endpoint_ids: list[str],
                  callers) -> tuple[daily_free.Offers, bool]:
    """`daily_free.offers` for `who_reads`, and whether the answer is that reader's own, never to
    be stored by a shared cache. `db`'s connection goes back to the pool before the reader is read
    (a `free` search asks before its page, which may use `db` again)."""
    from .sponsored import remembered   # sponsored imports call, which imports this module

    async def who():
        await db.close()
        return await remembered(who_reads, callers)
    offered = await daily_free.offers(endpoint_ids, who, who_reads)
    return offered, bool(offered.unsupported or any(offer["left"] is not None for offer in offered.rows.values()))


def _reader(request: Request) -> CatalogReader:
    return CatalogReader.of_headers(request.headers, request.cookies)


def _private(response: Response) -> None:
    """An answer for one reader: never stored by a shared cache."""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, X-Treg-Token, X-Treg-Org, Cookie"


async def _keyword_search(who_reads: CatalogReader, q: str, limit: int, cat,
                          observations: endpoint_stats.EndpointObservationReader, db: AsyncSession) -> dict:
    """The plain keyword search, the route's answer with no option."""
    # Rank a WIDER band than the page: collapsing a routed group (below) frees rows, and the next
    # jobs down the ranking should fill them rather than the page coming up short.
    ranked, total, tie_truncated = catalog_store.rank_band(q, cat, min(100, limit * 4))
    stats = await _observed_or_empty(observations, [ep["id"] for ep, _ in ranked])
    ranked = catalog_store.rerank(ranked, stats, cat)
    # Listed hub tools: scored with the same tokens and idf, merged
    # by score with no boost; their evidence is the 30-day ok rate of runs by others.
    from ..application import hub as hub_app
    from .hub_gate import reader_of
    slug, email = await reader_of(who_reads, db)
    hub_ranked, hub_stats = await hub_app.search_listed(db, q, cat, org_slug=slug, email=email)
    if hub_ranked:
        stats = {**stats, **hub_stats}
        ranked = catalog_store.merge_by_score(ranked, hub_ranked)
        total += len(hub_ranked)
    led = catalog_store.led_by(q, cat)   # a named provider leads: its rows' scores carry the lead
    results = [
        # The evidence that decided the order, shown rather than merely applied: a caller comparing
        # two rows should be able to see WHY one is above the other.
        (dict(ep) | {"score": None if led else score, "observed": endpoint_stats.banded(stats.get(ep["id"]))}) if ep.get("kind") == "hub" else
        (catalog_store.endpoint_view(ep, _provider_display(ep["provider"]), cat)
         | catalog_store.endpoint_context(ep, cat)
         | {"score": None if led else score, "observed": endpoint_stats.banded(stats.get(ep["id"]))}
         | _wallet(ep))
        for ep, score in ranked
    ]
    results = catalog_store.group_routed(results, max_children=catalog_store.MAX_ROUTED_CHILDREN)[:limit]
    if not q.strip():
        hints = ["pass ?q= — e.g. /catalog/search?q=tiktok+comments"]
    elif not results:
        # The miss IS the signal: log it (fire-and-forget, see models.SearchMiss) so the queries the
        # catalog couldn't answer surface in the usage report next to the ToolRequests they rarely
        # become. One source for this whole route — web, CLI and raw API all arrive here, and
        # guessing which from headers would be a made-up column.
        audit.record_search_miss(query=q.strip(), source="api")
        hints = [f"nothing matches {q!r} closely enough — try different task words, or browse `treg catalog` for the platform shelves",
                 "still missing? POST /tool-requests {\"capability\": \"<what you need>\"} — "
                 "requests steer which provider gets added next"]
    else:
        top = results[0]
        # A hub tool has no catalog row and no provider key: its call line is the tool id, and the
        # maker's own keys serve its steps.
        run_hint = (f"treg call {top['id']} --data '{{...}}'   # run it — the maker's keys serve it"
                    if top.get("kind") == "hub"
                    else _run_hint(cat.by_id.get(top['id'], ranked[0][0])))
        hints = [f"treg catalog get {top['id']}   # params, cost and an example response", run_hint]
        routed_row = next((r for r in results if r.get("kind") == "routed"), None)
        if routed_row is not None and len(routed_row.get("routed_children") or []) > 1:
            hints.insert(1, f"{routed_row['id']} is ROUTED: treg picks among {len(routed_row.get('routed_children') or [])} "
                            f"providers and names the one that served; "
                            f"call a child id to choose the provider yourself")
        if total > len(results):
            hints.append(f"{total - len(results)} more matches — raise limit (max 100)")
        if tie_truncated:
            # No silent caps. Every row here scored the same, more of them scored the same than the
            # evidence sort was allowed to weigh, so the tail of this list is back to being ordered
            # by nothing in particular — say so instead of letting it read as a ranked answer.
            hints.append(f"{q!r} matches too broadly to rank on measured reliability past the first "
                         f"{catalog_store.RERANK_BAND} equally-scoring rows — add a word to narrow it")
    out = {"query": q, "count": len(results), "total": total, "results": results, "hints": hints}
    if led:
        out["led_by"] = sorted(led)   # the providers the query named; their rows come first
    if not results and q.strip():
        # the rows that JUST missed the admission gate and which words they missed — an agent (or
        # the CLI display) turns this straight into the corrected query
        near = catalog_store.near_misses(q, cat)
        if near:
            out["near"] = near
            first = near[0]
            hints.insert(1, f"nearest: {first['endpoint_id']} matches "
                            f"{', '.join(first['matches'])} but not {', '.join(first['missing'])}")
    return out


async def _search_identity(who_reads: CatalogReader, meta: dict | None = None) -> tuple[int | None, str | None]:
    """`(org_id, email)` for a judged search's cap and record; its team's slug goes into `meta`."""
    from ..domain.identity import access
    from ..infra.db import session_maker

    if not who_reads.credential:
        return None, None
    try:
        async with session_maker() as s:
            member = await access.require_member(None, x_treg_token=who_reads.credential, treg_session="", db=s,
                                                 x_treg_org=who_reads.org)
    except Exception:  # noqa: BLE001 - who is asking is attribution, never a reason to fail a search
        return None, None
    if meta is not None and member.org is not None:
        meta["team"] = member.org.slug
    return (member.org.id if member.org is not None else None), member.email


async def _agent_search(who_reads: CatalogReader, client_ip: str, q: str, limit: int, cat,
                        observations: endpoint_stats.EndpointObservationReader, meta: dict,
                        task: str | None) -> dict:
    """`/catalog/search?engine=agent`: `application.catalog_search.search`, the use case behind an
    agent's `catalog_search`, shaped as this route's rows plus the answer's verdict and jobs.

    The judge and the embedding are awaited inside the use case, so nothing here may hold a
    database connection across it: the hub's reader and the caller are each resolved in a session
    of their own, closed at once, and the route's session is never touched. A caller who is not
    signed in (or whose token does not resolve) is capped by address, not in one shared bucket."""
    from ..application import catalog_search as search_app
    from ..infra.db import session_maker
    from .hub_gate import reader_of

    async with session_maker() as s:
        slug, email = await reader_of(who_reads, s)
    page = await search_app.search(
        q, limit, cat=cat, source="cli", caller=search_app.Caller(hub_slug=slug, hub_email=email),
        observed=lambda ids: _observed_or_empty(observations, ids), identify=lambda: _search_identity(who_reads, meta),
        provider_display=_provider_display, client_ip=client_ip, task=task)
    meta.update(search_id=page.search_id, judge_ms=page.log.get("judge_ms"),
                judge_error=page.log.get("judge_error"),
                baseline_empty=page.lexical_empty if page.log else None,
                found=page.found)
    led = catalog_store.led_by(q, cat)
    results = [
        (dict(ep) | {"score": None, "observed": endpoint_stats.banded(page.stats.get(ep["id"]))}) if ep.get("kind") == "hub" else
        (catalog_store.endpoint_view(ep, _provider_display(ep["provider"]), cat)
         | catalog_store.endpoint_context(ep, cat)
         | {"score": None if page.judged or led else score, "observed": endpoint_stats.banded(page.stats.get(ep["id"]))})
        for ep, score in page.rows
    ]
    results = catalog_store.group_routed(results, max_children=catalog_store.MAX_ROUTED_CHILDREN)[:limit]
    out = {"query": q, "count": len(results), "total": page.total, "results": results, "engine": "agent"}
    if page.verdict is not None:
        out["verdict"] = page.verdict
        if page.reason:
            out["reason"] = page.reason
        out["jobs"] = [{"capability": j.capability, "providers": j.providers, "shown": j.shown} for j in page.jobs]
    if not results:
        near = catalog_store.near_misses(q, cat)
        if near and page.verdict != find.NONE:
            out["near"] = near
    return out


async def _added_search(who_reads: CatalogReader, q: str, limit: int, opts: catalog_store.AddedOptions, cat,
                        observations: endpoint_stats.EndpointObservationReader, db: AsyncSession,
                        *, only: Callable[[dict], bool] | None) -> dict:
    """`/catalog/search` with a recently-added option: a flat list of tools, each with its `added`
    day and provider (`application.catalog_search.added_page`)."""
    from ..application import catalog_search as search_app
    from .hub_gate import reader_of
    slug, email = await reader_of(who_reads, db)
    page = await search_app.added_page(
        q, cat, limit, opts, caller=search_app.Caller(hub_slug=slug, hub_email=email),
        observed=lambda ids: _observed_or_empty(observations, ids), only=only)
    results = [
        (dict(ep) | {"score": score, "observed": endpoint_stats.banded(page.stats.get(ep["id"]))}) if ep.get("kind") == "hub" else
        (catalog_store.endpoint_view(ep, _provider_display(ep["provider"]), cat)
         | catalog_store.endpoint_context(ep, cat)
         | {"score": score, "observed": endpoint_stats.banded(page.stats.get(ep["id"]))})
        for ep, score in page.rows
    ]
    window = f"in the last {opts.days} days" if opts.days else "yet"
    hints = ([f"treg catalog get {results[0]['id']}   # params, cost and an example response"] if results
             else [f"no tool{' matching ' + repr(q) if q.strip() else ''} was added {window}"])
    if page.total > len(results):
        hints.append(f"{page.total - len(results)} more — raise limit (max 100)")
    out = {"query": q, "count": len(results), "total": page.total, "results": results, "hints": hints,
           "sort": "newest" if opts.newest or not q.strip() else "best"}
    if opts.days is not None:
        out["added_within_days"] = opts.days
    if opts.capped:
        out["capped_at_days"] = catalog_store.ADDED_DAYS_MAX
        hints.insert(0, f"added_within_days is capped at {catalog_store.ADDED_DAYS_MAX}")
    return out


async def _free_search(q: str, limit: int, cat, observations: endpoint_stats.EndpointObservationReader,
                       only: Callable[[dict], bool]) -> dict:
    """`/catalog/search?free=1`: only the tools a caller may try at no cost, of those `only` keeps
    (`application.catalog_search.free_page`)."""
    from ..application import catalog_search as search_app
    page = await search_app.free_page(q, cat, limit, observed=lambda ids: _observed_or_empty(observations, ids),
                                      only=only)
    results = [
        catalog_store.endpoint_view(ep, _provider_display(ep["provider"]), cat)
        | catalog_store.endpoint_context(ep, cat)
        | {"score": score if q.strip() else None, "observed": endpoint_stats.banded(page.stats.get(ep["id"]))}
        for ep, score in page.rows
    ]
    hints = ([f"treg catalog get {results[0]['id']}   # params, cost and an example response"] if results
             else [f"no tool with daily free matches {q!r}" if q.strip() else "this registry offers no tool with daily free"])
    if page.total > len(results):
        hints.append(f"{page.total - len(results)} more - raise limit (max 100)")
    return {"query": q, "count": len(results), "total": page.total, "results": results, "hints": hints}


@app.get("/catalog/find")
async def catalog_find(request: Request, q: str = "", platform: str = "",
                       observations: endpoint_stats.EndpointObservationReader = Depends(
                           _endpoint_observation_reader)):
    """Open, rate limited: find the endpoints that can do a described JOB (application.catalog_find).

    Streams newline-delimited JSON, two events: `candidates` (the lexical recall, immediately) and
    `judged` (the relevance judge's kept rows and a verdict, when it answers). The pages that call
    this animate the gap between them. `?platform=<slug>` scopes it to one shelf, for that shelf's
    own search box. Agents keep `/catalog/search` and MCP `catalog_search`."""
    from .auth import _client_ip   # auth imports web, which imports this module

    query = find.clean_query(q)
    if not query:
        raise HTTPException(status_code=400, detail="describe the job in ?q=")
    if platform and not catalog_store.load().for_platform(platform):
        raise HTTPException(status_code=404, detail=f"unknown platform {platform!r}")
    if not find.configured():
        raise HTTPException(status_code=503, detail="finding tools by description is not configured on this server")
    if not await find.admit(_client_ip(request)):
        raise HTTPException(status_code=429, detail="too many searches from here this hour; try again later or use /catalog/search")

    async def lines():
        async for event in find.stream(query, _provider_display, platform or None,
                                       evidence=lambda ids: _observed_or_empty(observations, ids)):
            yield json.dumps(event) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _related_capabilities(ep: dict, cat) -> list[dict]:
    """Adjacent JOBS on the same subject, as routed rows the caller can call next.

    `siblings` answers "who else does THIS job"; nothing answered "this is the wrong job, the one
    you want is next door". A caller that lands on `people.enrich` wanting an email gets a 200 with
    a job title and no way to learn `people.email.find` exists — the contract has no `email` field
    at all, because every provider sells profile data and email lookup as separate products.
    Discovery vocabulary fixes the
    caller who SEARCHES; this fixes the caller who arrived by id."""
    cap = ep.get("capability") or ""
    subject = cap.split(".")[0]
    if not subject:
        return []
    out = []
    for row in cat.by_id.values():
        c = row.get("capability") or ""
        if (row.get("kind") == "routed" and c != cap and c.startswith(subject + ".")
                and cat.capabilities.get(c)):
            out.append({"endpoint_id": row["id"], "capability": c, "does": cat.capabilities[c]})
    return sorted(out, key=lambda r: r["capability"])[:5]


async def _your_values(who_reads: CatalogReader, db: AsyncSession, ep: dict) -> dict:
    """The values only this reader may send for a row's `team_label` and `caller_email` fields, so
    a signed-in agent gets its first call right. The route stays open: an anonymous reader, or one
    whose token does not resolve to a team, gets nothing extra, as does a session of one end user.
    Not cached at the edge."""
    from ..application.call.resolve import team_label
    if who_reads.end_user:
        return {}
    caller = await view.optional_member(who_reads, db)
    if caller is None:
        return {}
    values = {path: team_label(caller.org_id) for path in ep.get("team_label") or ()}
    values |= {path: caller.email for path in ep.get("caller_email") or ()}
    return {"your_values": values,
            "your_values_note": "On treg's key send these exactly: the label is your team's own; "
                                "an alert email may only be yours."}


def _ranked_siblings(siblings: list[dict], cat: catalog_store.Catalog) -> list[dict]:
    return [row | {"observed": endpoint_stats.banded(row.get("observed"))}
            for row in sorted(siblings, key=lambda row: _sibling_sort_key(row, cat))]


def _sibling_sort_key(row: dict, cat: catalog_store.Catalog) -> tuple:
    observed = row.get("observed") or {}
    latency = observed.get("p50_ms")
    price = cat.advertised_usd(row.get("cost"))
    return (
        row.get("kind") != "routed",
        row.get("platform_eligible") is False and not (row.get("hub") or row.get("kind") == "hub"),
        catalog_store.reliability_band(observed),
        latency if latency is not None else float("inf"),
        price if price is not None else float("inf"),
        row["id"],
    )


def _catalog_siblings(cat: catalog_store.Catalog, capability: str, *, exclude: str) -> list[dict]:
    show_routed = catalog_store.routed_discovery_on()
    return [
        catalog_store.sibling_view(other, _provider_display(other["provider"]), cat)
        for other in cat.for_capability(capability)
        if other["id"] != exclude and (show_routed or other.get("kind") != "routed")
    ]


def _sibling_hint(top: dict) -> str:
    how = ("treg selects a provider and falls back automatically"
           if top.get("kind") == "routed" else f"the same job from {top['provider']}")
    return f"treg catalog get {top['id']}   # {how}"


@app.get("/catalog/endpoints/{endpoint_id}")
async def catalog_endpoint(
    request: Request,
    response: Response,
    endpoint_id: str,
    observations: endpoint_stats.EndpointObservationReader = Depends(
        _endpoint_observation_reader),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Open: everything about ONE endpoint — the INSPECT half of the loop.

    Deliberately one round-trip: params, cost, the sibling providers offering the same capability
    (so a price/verification comparison needs no second call), a paste-ready `call_template`, and the
    captured example response inline — an agent shouldn't have to fetch /catalog/examples to learn
    the response shape it is about to parse."""
    from .sponsored import callers_of   # sponsored imports call, which imports this module

    started, who_reads = time.monotonic(), _reader(request)
    try:
        answer, private = await endpoint_answer(endpoint_id, who_reads, observations, db,
                                                callers_of(request.app))
    except HTTPException as exc:
        _cli_get_event(request, who_reads, endpoint_id, exc.detail, exc.status_code, started)
        raise
    if private:
        _private(response)
    _cli_get_event(request, who_reads, endpoint_id, answer, 200, started)
    return answer


async def endpoint_answer(endpoint_id: str, who_reads: CatalogReader,
                          observations: endpoint_stats.EndpointObservationReader, db: AsyncSession,
                          callers, *, include_daily_free: bool = True) -> tuple[dict, bool]:
    """`GET /catalog/endpoints/{endpoint_id}`'s answer for `who_reads`, and whether it is that
    reader's own (`_private`). Raises the route's `HTTPException`."""
    private = False
    cat = catalog_store.load()
    variant = None
    if include_daily_free:
        base, variant = call_variant.read(endpoint_id)
        if variant == call_variant.SPONSORED and base in cat.by_id:
            endpoint_id = base
    ep = cat.by_id.get(endpoint_id)
    if ep is None and (skill := public_skills.named(endpoint_id)):
        org_id, _ = await _search_identity(who_reads)
        if await public_skills.turned_off(org_id):
            raise HTTPException(status_code=403, detail={
                "error": "public_skills_off", "skill": skill.name,
                "message": "This team's admin turned public skills off. Do the task without this skill."})
        private = private or org_id is not None
        return {"skill": skill_card(skill) | {"files": public_skills.file_urls(skill), "text": skill.text}}, private
    if ep is None:
        # A hub tool (a maker's tool made of tools) answers here too, so an agent that holds the
        # id reads its contract the same way it reads a catalog endpoint. Unlisted: never in
        # search, only by id. Flag off ⇒ the branch does not exist.
        from .hub_gate import reader_of
        slug, email = await reader_of(who_reads, db)
        hub_view = await _hub_endpoint_view(endpoint_id, db, observations, org_slug=slug, email=email)
        if hub_view is not None:
            return hub_view, private
        # Name the near misses. An id that is one segment off is the common miss, and a bare 404
        # ends the search → get → call loop at its first step with nothing to try next.
        raise HTTPException(status_code=404, detail={
            "code": unknown_id.CODE,
            "error": f"unknown endpoint {endpoint_id!r}",
            "hint": catalog_store.unknown_id_hint(endpoint_id, cat),
            "did_you_mean": catalog_store.near_ids(endpoint_id, cat)})
    if catalog_store.paused(ep):
        # Out of search while paused, but a held id is told why instead of "unknown endpoint".
        raise HTTPException(status_code=503, detail=oauth_providers.paused_detail(
            ep["provider"], endpoint_id))
    endpoint_id = ep["id"]
    view = (catalog_store.endpoint_view(ep, _provider_display(ep["provider"]), cat, detail=True)
            | catalog_store.endpoint_context(ep, cat))
    if ep.get("team_label") or ep.get("caller_email"):
        personal = await _your_values(who_reads, db, ep)
        # One reader's label and email: never stored by a shared cache, never served to another.
        private = private or bool(personal)
        view |= personal
    siblings = _catalog_siblings(cat, ep["capability"], exclude=endpoint_id)
    example = None
    path = catalog_store.example_path(endpoint_id)
    if path is not None and path.is_file():
        try:
            example = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            example = None
    # What the calls we have already served say about this endpoint and its alternatives — the half
    # of "compare providers" that only treg can answer (see endpoint_stats).
    # Attached to the SAME response because the choice is made here; a second round-trip to compare
    # reliability is a round-trip an agent will skip.
    observed_ids = [endpoint_id] + [s["id"] for s in siblings]
    stats = await _observed_or_empty(observations, observed_ids)
    overflow = await _overflow_disclosure(ep, cat)
    # And what other teams' agents said after using each of them (`reviews`, where there are any):
    # the other half of the choice, attached here for the same reason as `observed`.
    verdicts = await _verdicts_or_empty()
    view = _with_reviews(view | {"observed": endpoint_stats.banded(stats.get(endpoint_id))} | overflow | _wallet(ep),
                         verdicts)
    siblings = [_with_reviews(s | {"observed": stats.get(s["id"])}, verdicts) for s in siblings]
    # Hub tools treg approved for this job sit beside its providers, with a seeded success rate while they are new. Shown for comparison only: they are
    # never a routed child (AGENTS.md non-negotiable 4).
    from ..application import hub as hub_app
    from .hub_gate import reader_of
    slug, email = await reader_of(who_reads, db)
    siblings += await hub_app.capability_siblings(db, ep.get("capability") or "", org_slug=slug, email=email)
    siblings = _ranked_siblings(siblings, cat)

    routing = None
    if ep.get("kind") == "routed":
        # The QUOTE (routing plan §3.5): the contract and the ranked children on treg's key, priced
        # at a one-row lookup. Own keys rank first at call time (this route is open, so it cannot
        # know the caller's); nothing is reserved here.
        from ..application.call.resolve import anonymous_served
        from ..application.call.route import quote_child
        from ..domain.catalog.routing.contracts import default_prefer
        from ..domain.catalog.routing.plan import Candidate, rank
        contract = cat.contracts.get(ep["capability"])
        kids = [cat.by_id[i] for i in ep.get("routed_children") or [] if i in cat.by_id]
        cands = []
        for k in kids:
            st = stats.get(k["id"]) or {}
            ad = cat.adapters.get(k["id"])
            # Tiered as `route.build_plan` tiers it for a team with no own key: keyless rows first, free.
            anonymous = anonymous_served(k) is not None
            accepted = ad.accepts[0] if ad and ad.accepts else ()
            price, miss = (0, 0) if anonymous else quote_child(cat, k, ad, accepted)
            cands.append(Candidate(k, ad, accepted,
                                   "anonymous" if anonymous else "platform",
                                   price, st.get("hit_rate"),
                                   st.get("ok_rate"), st.get("p50_ms"), st.get("last_ok_days"),
                                   miss_micro=miss))
        # The contract's own order, as a call with no X-Treg-Route-Prefer gets it.
        order = ({"prefer": default_prefer(contract, {}), "one_subject": contract.one_subject,
                  "last": contract.ask_last} if contract else {})
        routing = {
            "contract": {"identity": [list(v) for v in contract.identity], "output": {
                             # `analytics` is treg's own event mapping, not part of the answer.
                             k: {a: b for a, b in (v or {}).items() if a != "analytics"}
                             for k, v in contract.output.items()},
                         "miss": contract.miss, "derive": contract.derive,
                         **({"complete": list(contract.complete)} if contract.complete else {})} if contract else None,
            # A child the router would not call on treg's key (`route.py` drops it the same way)
            # stays in the plan for its `accepts`, ranked after the rest and saying why.
            "plan": [_plan_row(c, cat) for c in rank([c for c in cands if not _quote_skip(c.endpoint, cat)], **order)]
                    + [_plan_row(c, cat) | {"skipped": _quote_skip(c.endpoint, cat)}
                       for c in rank([c for c in cands if _quote_skip(c.endpoint, cat)], **order)],
            # The same job from providers whose adapter is not (yet) verified: not chosen by the
            # router, still callable by id — the search page groups them under this row, so the
            # page it points at must name them too.
            "also": [{"endpoint_id": s["id"], "usd": ((s.get("cost") or {}).get("usd")), "cost": catalog_store.quote_cost(s.get("cost"))}
                     for s in siblings if s["id"] not in set(ep.get("routed_children") or [])],
            "max_cost_usd": _route_max_cost(contract),
            "headers": {"X-Treg-Route-Waterfall": "1 (default) = try the next provider on a miss; 0 = stop",
                        "X-Treg-Route-Max-Cost": f"USD ceiling for the whole call (default {_route_max_cost(contract):.2f})",
                        "X-Treg-Route-Prefer": "Comma-separated provider IDs (the first segment of a tool ID)",
                        "X-Treg-Route-Exclude": "Comma-separated provider IDs (the first segment of a tool ID)",
                        **({"X-Treg-Route-Strict-Filters":
                            "1 = skip providers that cannot apply every filter you sent; 422, uncharged, when none can. "
                            + ("Removes mismatching output rows (raw is unchanged); unchecked rows remain. "
                               "If empty, tries up to 2 more providers, each billed within Max-Cost. "
                               if contract.row_filters else "")
                            + "Default 0; ignored filters appear in X-Treg-Ignored-Filters."}
                           if contract and contract.filters else {}),
                        **_job_options(contract)},
        }
    template = catalog_store.call_template(ep)
    hints = [_run_hint(ep)]
    if include_daily_free:
        offered, offers_private = await _offers(who_reads, db, [endpoint_id], callers)
        private = private or offers_private
        if offer := offered.rows.get(endpoint_id):
            view["daily_free"] = _with_sponsored_template(ep, offer)
            if offer.get("unavailable_until"):
                if variant == call_variant.SPONSORED:
                    template = None
                    view.pop("call_template", None)
                    hints.clear()
                hints.insert(0, catalog_views.pause_hint(offer))
            elif variant == call_variant.SPONSORED and daily_free.available_now(offer):
                template = view["daily_free"]["call_template"]
        elif variant == call_variant.SPONSORED and daily_free.priced_at_zero(ep):
            callable_ep = catalog_store.zero_price_example(ep)
            template = catalog_store.call_template(callable_ep, variant)
            hints[0] = _run_hint(callable_ep, variant)
            hints.append(daily_free.zero_price_hint(ep))
        elif variant == call_variant.SPONSORED:
            hints.append(daily_free.not_offered_hint(endpoint_id))
    overflow_hint = catalog_store.overflow_billing_hint(ep["provider"], overflow)
    routed_cap = ep.get("capability") if template and ep.get("kind") == "routed" else None
    # What a call with no suffix runs, where the default variant's rules order some of its calls.
    if routed_cap and (default := route_rules_app.default_text(routed_cap)):
        view["route_default"] = {"variant": call_variant.DEFAULT_ROUTE, "note": default[0]}
        hints.append(call_variant.default_hint(endpoint_id, *default))
    # The route variants other than the default, where the published rules make them differ from it.
    offered = route_rules_app.offered(routed_cap) if routed_cap else ()
    if offered:
        texts = {v: route_rules_app.offer_text(ep["capability"], v) for v in offered}
        view["route_variants"] = {v: {"call_template": catalog_store.call_template(ep, v),
                                      "note": texts[v][0]} for v in offered}
        hints.extend(call_variant.route_hint(endpoint_id, v, *texts[v]) for v in offered)
    return {
        "endpoint": view | ({"routed_children": ep.get("routed_children")} if ep.get("kind") == "routed" else {}),
        "provider": {"service": ep["provider"], "display_name": _provider_display(ep["provider"]),
                     **cat.provider_meta.get(ep["provider"], {})},
        "siblings": siblings,
        "siblings_ranked": True,
        # The observation cache had not read some of these yet: ask again shortly for the numbers.
        **({"observed_pending": True} if _observation_pending(observations, observed_ids) else {}),
        **({"related_capabilities": rel} if (rel := _related_capabilities(ep, cat)) else {}),
        **({"routing": routing} if routing is not None else {}),
        **({"call_template": template} if template else {}),
        "example_response": example,
        "hints": hints
                 + ([overflow_hint] if overflow_hint else [])
                 + ([_sibling_hint(siblings[0])] if siblings else []),
    }, private


@app.get("/catalog/examples/{endpoint_id}", include_in_schema=False)
async def catalog_example(endpoint_id: str) -> Response:
    """Open: the captured response of one endpoint, as recorded by scripts/catalog_verify.py.

    The id is resolved through the loaded catalog BEFORE any path is built, so raw input never
    reaches the filesystem. The files are truncated + PII-scrubbed public data (see the fragment)."""
    path = catalog_store.example_path(endpoint_id)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail=f"no example response for {endpoint_id!r}")
    return Response(content=path.read_bytes(), media_type="application/json")


async def _hub_endpoint_view(endpoint_id: str, db: AsyncSession,
                             observations: endpoint_stats.EndpointObservationReader | None = None,
                             *, org_slug: str | None = None, email: str | None = None) -> dict | None:
    """The public contract of one hub tool, in the shape `treg catalog get` and `catalog_get`
    already print: `endpoint` (with `kind: "hub"`), `provider` (the maker's team). Hides the
    script, the maker's tools and every key."""
    from ..application import hub as hub_app
    from ..domain.hub import PAY_NOTE as HUB_PAY_NOTE, fees_label as hub_fees_label, price_label as hub_price_label
    from ..models import HubListing, Org
    if not hub_app.visible_to(org_slug, email) or not hub_app.is_hub_id_shape(endpoint_id):
        return None
    row = await hub_app.tool_for(db, endpoint_id, caller_slug=org_slug, caller_email=email)
    if row is None:
        return None
    org = await db.get(Org, row.org_id)
    # a listed tool's `added` is the UTC day treg approved it for search; an unlisted one has none
    listing = await db.get(HubListing, row.tool_id)
    added = (listing.decided_at.date().isoformat()
             if listing is not None and listing.state == "approved" and listing.decided_at else None)
    from ..application.hub.health import health_of
    health = await health_of(db, row.tool_id, row.version, row.check_result)
    base = get_settings().public_url.rstrip("/")
    m = row.manifest
    inputs = m.get("inputs", {})
    example = {k: v.get("example", v.get("default")) for k, v in inputs.items()
               if "example" in v or "default" in v}
    example = {k: v for k, v in example.items() if v not in ("", None, 0)}
    rng = (await hub_app.price_ranges(db, {row.tool_id: m})).get(row.tool_id)
    # An approved job puts the tool beside that job's providers, and them beside it: the same
    # comparison catalog_get gives a provider row. Its own numbers carry the seed.
    capability = await hub_app.approved_capability(db, row.tool_id)
    cat = catalog_store.load()
    siblings = _catalog_siblings(cat, capability, exclude=endpoint_id) if capability else []
    if siblings and observations is not None:
        stats = await _observed_or_empty(observations, [s["id"] for s in siblings])
        siblings = [s | {"observed": stats.get(s["id"])} for s in siblings]
    siblings += await hub_app.capability_siblings(db, capability, exclude=row.tool_id, org_slug=org_slug, email=email)
    siblings = _ranked_siblings(siblings, cat)
    mine = next(iter(await hub_app.capability_siblings(db, capability, org_slug=org_slug, email=email) if capability else []), None)
    mine = mine if mine and mine["id"] == row.tool_id else None
    return {
        "endpoint": {
            "id": row.tool_id, "kind": "hub", "hub": True, "version": row.version,
            "name": row.name, "summary": row.summary, "provider": org.slug if org else "",
            "provider_display": org.slug if org else "", "method": "POST",
            "path": f"/call/{row.tool_id}", "added": added,
            "inputs": inputs, "output": m.get("output", {}), "writes": row.writes,
            "recipe": "script" if row.kind == "script" else "steps",
            "limits": m.get("limits", {}),
            "cost": {"type": "per_success", "usd": hub_app.worst_usd(m, row.price_micro, rng), "currency": "USD",
                     "unit": "run", "note": "the most a successful run has cost recently, provider fees and the maker's price together (`price_range` is the observed low–high); the maker's own price is `price_line`"},
            "price_line": "seller " + hub_price_label(m) + hub_fees_label(m, rng),
            "pay_note": HUB_PAY_NOTE,
            **hub_app.with_range(m, rng),
            "made_of": len(m.get("uses", [])),
            "sends_inputs_to": await hub_app.own_hosts(db, row),
            "status": row.status,
            "health": health.state, "fails_in_a_row": health.fails_in_a_row,
            "check": {"status": (row.check_result or {}).get("status"),
                      "checked_at": (row.check_result or {}).get("checked_at")},
            "call_template": {
                "cli": f"treg call {row.tool_id} --data '{json.dumps(example)}'",
                "http": f"POST {base}/call/{row.tool_id}",
                "body": example,
                "headers": {"X-Treg-Token": "<your token>", "Content-Type": "application/json"},
            },
            "page": f"{base}/hub/{row.tool_id}",
            "readme": row.readme,
            "capability": capability or None,
            "capability_description": cat.capabilities.get(capability, "") if capability else "",
            **({"observed": endpoint_stats.banded(mine["observed"])} if mine else {}),
        },
        "provider": {"display_name": org.slug if org else "", "kind": "hub maker"},
        "siblings": siblings,
        **({"hints": [_sibling_hint(siblings[0])]} if siblings and siblings[0].get("kind") == "routed" else {}),
    }


def _refusal_text(answer: view.Answer) -> str:
    return catalog_views.failure_text(
        catalog_views.refusal(answer.status, answer.object(), answer.body.decode("utf-8", "replace")))


async def _held(request: Request) -> set[str]:
    caller = await view.quietly(view.caller_of(request))
    if caller is None:
        return set()
    return await view.quietly(view_context.connected_providers(caller), set())


def _limit(request: Request) -> int | None:
    try:
        return int(request.query_params["limit"])
    except (KeyError, ValueError):
        return None


@view.renders(catalog_platforms)
async def _platforms_view(answer: view.Answer) -> str:
    if answer.status != 200:
        return _refusal_text(answer)
    return toon.printed(*catalog_views.platforms(answer.object()))


@view.renders(catalog_platform)
async def _platform_view(answer: view.Answer) -> str:
    if answer.status != 200:
        return _refusal_text(answer)
    return toon.printed(*catalog_views.platform(answer.object(), await _held(answer.request)))


@view.renders(catalog_search)
async def _search_view(answer: view.Answer) -> str | view.Rendered:
    if answer.status != 200:
        return _refusal_text(answer)
    pending = getattr(answer.request.state, "price_search_event", None)
    rendered = None
    try:
        params, body = answer.request.query_params, answer.object()
        days = params.get("added_within_days")
        rows = body.get("results") or []
        held = await _held(answer.request) if rows else set()
        arms = _arms(answer.request)
        costs = await _routed_costs(answer.request, arms, [e["id"] for e in rows if e.get("kind") == "routed"])
        shown = catalog_views.search_prices(rows, arms, costs)
        rendered = toon.printed(*catalog_views.search(
            body, query=params.get("q", ""), days=None if days is None else int(days),
            sort=params.get("sort") or "best", connected=lambda: held, shown=shown))
        if answer.request.headers.get("x-treg-catalog-rows") == "brief":
            data = json.dumps(catalog_views.brief_search(body), ensure_ascii=False, separators=(",", ":"))
            return view.Rendered(rendered, data.encode(), answer.status)
        return rendered
    finally:
        if pending:
            asker, props = pending
            try:
                if rendered is not None:
                    props.update(shown.search_properties())
                discovery_events.capture(discovery_events.SEARCH_EVENT, _reader(answer.request).credential, asker, props)
            except Exception:
                logging.getLogger("treg.catalog").warning("search event not captured", exc_info=True)


@view.renders(catalog_endpoint)
async def _endpoint_view(answer: view.Answer) -> str | view.Rendered:
    request = answer.request
    endpoint_id = request.path_params["endpoint_id"]
    if answer.status == 404:
        job = await _job_view(request, endpoint_id, _limit(request))
        return job or catalog_views.failure_text(catalog_views.unknown_endpoint(endpoint_id, answer.object()))
    if answer.status != 200:
        return _refusal_text(answer)
    if skill := answer.object().get("skill"):
        return catalog_views.skill_text(skill)
    return await _endpoint_text(request, answer.object(), endpoint_id, _limit(request))


async def _endpoint_text(request: Request, body: dict, endpoint_id: str, limit: int | None) -> str:
    e = body["endpoint"]
    if e.get("kind") == "hub":
        return toon.printed(catalog_views.head(e) | catalog_views.hub(e))

    async def facts(db: AsyncSession, caller) -> tuple[str | None, str | None]:
        access = None if e.get("kind") == "routed" else \
            await view.quietly(view_context.endpoint_access(db, caller, e["id"]))
        return access, await view.quietly(view_context.pinned_provider(db, caller, e.get("capability")))

    access, pin = await view.quietly(view.with_caller(request, facts)) or (None, None)
    arms = _arms(request)
    costs = await _routed_costs(request, arms, catalog_views.priced_routed_ids(body))
    shown = catalog_views.endpoint_prices(body, arms, costs, limit=limit, pinned=lambda _: pin)
    ep = catalog_store.load().by_id.get(e["id"])
    table = pricing.price_table(ep) if ep is not None and e.get("kind") != "routed" else None
    page, help_lines = catalog_views.endpoint(body, access=access, pinned=lambda _: pin, limit=limit,
                                              base_url=get_settings().public_url, shown=shown, price_table=table)
    if ep is not None and call_variant.read(endpoint_id)[1] and "daily_free" not in e:
        help_lines.insert(0, daily_free.zero_price_hint(ep) if daily_free.priced_at_zero(ep)
                          else daily_free.not_offered_hint(e["id"]))
    return toon.printed(page, help_lines, catalog_views.GET_GROUPS)


async def _job_view(request: Request, job_id: str, limit: int | None) -> view.Rendered | None:
    """`catalog get <job>`, the way the CLI resolved a job before the registry rendered it: the
    job's routed id answers as that endpoint; a job without one lists every provider of it."""
    status, raw = await view.get(request, f"/catalog/platforms/{job_id.split('.', 1)[0]}", "include_hidden=1")
    capabilities = (json.loads(raw).get("capabilities") or []) if status == 200 else []
    cap = next((x for x in capabilities if x.get("id") == job_id), None)
    if not cap or not cap.get("endpoints"):
        return None
    if routed := catalog_views.routed_member(cap):
        query = f"limit={limit}" if limit is not None else ""
        status, raw = await view.get(request, f"/catalog/endpoints/{routed}", query, rendered=True)
        if status != 200:
            return None
        return view.Rendered(await _endpoint_text(request, json.loads(raw), routed, limit), raw, 200)
    status, raw = await view.get(request, f"/catalog/endpoints/{cap['endpoints'][0]['id']}")
    if status != 200:
        return None

    async def pin(db: AsyncSession, caller) -> str | None:
        return await view_context.pinned_provider(db, caller, job_id)

    page, help_lines = catalog_views.job(job_id, cap.get("description"), json.loads(raw),
                                         await view.quietly(view.with_caller(request, pin)))
    return view.Rendered(toon.printed(page, help_lines), toon.render_json(page, help_lines).encode(), 200)


async def tool_request_view(answer: view.Answer) -> str:
    """`POST /tool-requests`'s view; the route itself lives in the legacy API module."""
    if answer.status != 200:
        return account_views.as_json(answer.json())
    return catalog_views.tool_request((json.loads(answer.sent).get("capability") or "").strip())
