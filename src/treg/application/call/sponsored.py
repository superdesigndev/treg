"""A sponsored call: one the deployment or a sponsor pays for, admitted and finished by the policy
extension's sponsor points (`policy.on_sponsor`), on treg's own key, with no money moved and nothing
recorded but its call event and the team's first one (`first_free_call`) (docs/context/architecture/policy-extensions.md, "Sponsored calls")."""
from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable

from ... import policy
from ...config import get_settings
from ...domain import money
from ...domain.governance import access as access_policy
from ...infra.db import session_maker
from ...domain.catalog.routing.plan import call_fee_micro
from ...domain.catalog.store import Catalog, load as load_catalog, zero_price
from . import first_free_call
from .admission import _read_team_facts
from .resolve import (END_USER_HEADER, MarketplaceCall, _catalog_endpoint_for, capability_pins, pinned_away,
                      sponsored_refusal)
from .types import (AuthorizationFailed, CallContext, CallerSnapshot, GatewayFailed, ResolutionFailed,
                    SponsoredCall, UpstreamResponse)

# What the sponsored service routes on `/call/`.
METHODS = ("GET", "POST")
DEADLINE_MARGIN_S = 5
RETRY_AFTER_S = 5


def paid_call(endpoint_id: str) -> str:
    return f"Paid call: `{endpoint_id}` without `:free`."


def unservable(ep: dict) -> str | None:
    """Why no sponsored call can ever be served `ep`, or None, from the catalog alone: a method the
    sponsored service does not route (`METHODS`), or a row treg's key cannot serve
    (`resolve.sponsored_refusal`)."""
    method = (ep.get("method") or "GET").upper()
    if method not in METHODS:
        return f"{method}, which a sponsored call cannot send"
    return sponsored_refusal(ep)


def without_platform_key(endpoint_ids: Iterable[str], cat: Catalog) -> dict[str, str]:
    """The endpoints among `endpoint_ids` whose provider has no platform key on this deployment,
    each with its provider: a sponsored call runs on treg's key, so none of them can be served.
    Settings change only with a restart, so this holds for the life of the process."""
    settings = get_settings()
    return {e: cat.by_id[e]["provider"] for e in sorted(endpoint_ids)
            if not settings.platform_key_for(cat.by_id[e]["provider"])}


def deadline_s() -> float:
    """The longest one sponsored call runs, from before its admission to its answer: the upstream's
    own timeout and a few seconds for treg's work around it. Without it a `retry-after` re-send or a
    body that keeps arriving could outlast the main service's forward, which waits longer than
    this (`routers.sponsored_forward`)."""
    return get_settings().call_timeout_s + DEADLINE_MARGIN_S


def past_deadline(endpoint_id: str | None) -> GatewayFailed:
    """A call `deadline_s` stopped; its grant was finished `failed`."""
    return GatewayFailed("sponsored_timeout", status_code=504, retry_after_s=RETRY_AFTER_S, detail={
        "error": "sponsored_timeout", "endpoint_id": endpoint_id,
        "message": (f"The free call did not finish within {deadline_s():g} s and was stopped, so it "
                    f"does not count as one. Try again in {RETRY_AFTER_S} s.")})


def internal_error(endpoint_id: str | None) -> GatewayFailed:
    """An exception treg did not expect while serving a sponsored call."""
    return GatewayFailed("unexpected_exception", status_code=500, detail={
        "error": "unexpected_exception", "endpoint_id": endpoint_id,
        "message": f"treg failed while serving this free call. Try again in {RETRY_AFTER_S} s."})


async def read_sponsored_call(caller: CallerSnapshot) -> SponsoredCall:
    """The caller's `SponsoredCall`, read now: the entry point that serves sponsored calls keeps it
    with the caller for up to a minute."""
    async with session_maker() as db:
        facts = await _read_team_facts(db, caller.org_id)
        rules = await access_policy.caller_deny_rules(caller, db)
        pins = await capability_pins(caller.org_id, db)
    return SponsoredCall(owner_email=facts.owner_email, org_has_paid=facts.has_paid, deny_rules=rules,
                         pins=pins, source=facts.owner_source)


def unsupported(caller: CallerSnapshot | None, *, end_user: bool, tags: bool) -> str | None:
    """Why a request can never make a sponsored call, whatever endpoint it names, or None. `tags` is
    whether the request carries tags of its own; a key's pinned tags count too. With no `caller`
    (not known yet, or anonymous) only the request decides."""
    if end_user:
        return f"A free call cannot act for an end user: send it without {END_USER_HEADER}."
    if tags or (caller is not None and caller.membership.pinned_tags):
        return "A free call cannot carry tags: send it without X-Treg-Meta, from a key with no pinned tags."
    return None


def routed_children(ep: dict, pins: Iterable[tuple[str, str]] = (), *, source: str = "") -> tuple[str, ...]:
    """The endpoints a sponsored call of the routed `ep` by a team whose source is `source` routes
    among: its children a pool pays for (`PolicyRegistry.sponsor_pool_for`) and those priced at $0,
    less those the team's capability `pins` refuse. Empty for any other row."""
    if ep.get("kind") != "routed":
        return ()
    registry, by_id = policy.registry, load_catalog().by_id
    return tuple(child for child in ep.get("routed_children") or ()
                 if (registry.sponsor_pool_for(child, source=source, route=ep["id"]) is not None
                     or zero_price(by_id.get(child) or {}))
                 and not pinned_away(by_id.get(child) or {"provider": ""}, pins))


def pools_of(endpoint: dict, pins: Iterable[tuple[str, str]] = (), source: str = "") -> tuple[policy.SponsorPool, ...]:
    """The pools that pay for a sponsored call of `endpoint` by a team whose source is `source` ('' for
    none, or for a caller not known) and whose capability `pins` allow it: the one that pays for it
    (`PolicyRegistry.sponsor_pool_for`), or for a routed row those of its sponsored children
    (`routed_children`). Empty when none does."""
    registry = policy.registry
    if endpoint.get("kind") == "routed":
        return tuple({pool.id: pool for child in routed_children(endpoint, pins, source=source)
                      if (pool := registry.sponsor_pool_for(child, source=source, route=endpoint["id"]))
                      is not None}.values())
    if pinned_away(endpoint, pins):
        return ()
    pool = registry.sponsor_pool_for(endpoint.get("id") or "", source=source)
    return (pool,) if pool is not None else ()


def row_balance(pool: policy.SponsorPool, balance: policy.PoolBalance | None,
                endpoint_id: str | None) -> policy.PoolBalance | None:
    """`balance` as it counts on the row `endpoint_id`: with the pool's narrower balance for that
    route, or its cap on each endpoint, when it has one."""
    if balance is None or endpoint_id is None:
        return balance
    narrow = balance.routes.get(endpoint_id)
    if narrow is None and balance.endpoint_limit is not None and endpoint_id in pool.endpoints:
        used = balance.endpoint_used.get(endpoint_id, 0)
        narrow = policy.PoolBalance(left=max(0, balance.endpoint_limit - used), limit=balance.endpoint_limit)
    if narrow is None:
        return balance
    resets = (balance.unavailable_until, narrow.unavailable_until)
    return policy.PoolBalance(left=min(balance.left, narrow.left), limit=min(balance.limit, narrow.limit),
                              unavailable_until=max((t for t in resets if t is not None), default=None))


def balance_context(caller: CallerSnapshot, facts: SponsoredCall) -> policy.SponsorBalanceContext:
    return policy.SponsorBalanceContext(
        org_id=caller.org_id,
        user_id=caller.user.id,
        caller_email=caller.user.email,
        owner_email=facts.owner_email,
        org_has_paid=facts.org_has_paid,
        org_created_at=caller.org.created_at,
        api_key_id=caller.api_key_id,
    )


async def has_calls_left(ep: dict, caller: CallerSnapshot, facts: SponsoredCall) -> bool:
    """Whether a pool that pays for the routed `ep` still has calls for this team now, or its balance
    is not known."""
    balances = await policy.registry.sponsor_balance(balance_context(caller, facts))
    found = [row_balance(pool, balances.get(pool.id), ep["id"]) for pool in pools_of(ep, facts.pins, facts.source)]
    return any(b is None or (b.left > 0 and b.unavailable_until is None) for b in found)


def sponsored_endpoint(rest: str, caller: CallerSnapshot, facts: SponsoredCall, *, tags: bool,
                       end_user: bool) -> dict:
    """The catalog row a sponsored call names, or the 400 that says why there is none to serve: an
    endpoint a pool pays for (as a child of `facts.route` when it is one), one priced at $0, or a
    routed one with `routed_children`."""
    ep = _catalog_endpoint_for(rest)
    registry = policy.registry
    if not registry.offers_sponsored_calls:
        raise ResolutionFailed("sponsored_not_offered", status_code=400, detail={
            "error": "sponsored_not_offered", "message": policy.SPONSOR_NOT_OFFERED.message})
    if ep is None or not (registry.sponsor_pool_for(ep["id"], source=facts.source, route=facts.route) is not None
                          or zero_price(ep) or routed_children(ep, facts.pins, source=facts.source)):
        raise ResolutionFailed("sponsored_not_offered", status_code=400, detail={
            "error": "sponsored_not_offered", "endpoint_id": rest,
            "message": f"`{rest}` has no free calls. {paid_call(rest)}"})
    why = unsupported(caller, end_user=end_user, tags=tags)
    if why is None:
        return ep
    raise ResolutionFailed("sponsored_unsupported", status_code=400, detail={
        "error": "sponsored_unsupported", "endpoint_id": ep["id"], "message": f"{why} {paid_call(ep['id'])}"})


def fewer_rows_fit(endpoint: dict, cap_micro: int) -> bool:
    """Whether asking `endpoint` for fewer rows can bring a request under a free call's cap: it bills
    per row, and its smallest request (one row, or one block of `per` rows) fits, raw like the hold
    the cap is checked against (`MarketplaceCall.held_micro`)."""
    cost = load_catalog().cost_view(endpoint.get("cost"), endpoint.get("provider")) or {}
    usd = cost.get("usd")
    if cost.get("type") != "per_result" or not isinstance(usd, (int, float)):
        return False
    return call_fee_micro(cost) + math.ceil(round(usd * (cost.get("per") or 1) * 1_000_000, 3)) <= cap_micro


async def admit(context: CallContext, mk: MarketplaceCall) -> None:
    """Ask the extension about the pool that pays (`PolicyRegistry.sponsor_pool_for`); keep its grant
    on `context` for `finish`, or raise its refusal. A child priced at $0 spends nothing, so it is
    neither asked nor counted."""
    if zero_price(_catalog_endpoint_for(mk.endpoint_id) or {}):
        return
    call = context.input
    caller, facts = call.caller, call.sponsored
    pool = policy.registry.sponsor_pool_for(mk.endpoint_id, source=facts.source, route=facts.route)
    if pool is None:
        raise ResolutionFailed("sponsored_not_offered", status_code=400, detail={
            "error": "sponsored_not_offered", "endpoint_id": mk.endpoint_id,
            "message": f"`{mk.endpoint_id}` has no free calls. {paid_call(mk.endpoint_id)}"})
    named = facts.route or mk.endpoint_id
    if pool.call_max_micro is not None and mk.held_micro > pool.call_max_micro:
        fewer = fewer_rows_fit(_catalog_endpoint_for(mk.endpoint_id) or {}, pool.call_max_micro)
        raise AuthorizationFailed("sponsored_over_cap", status_code=400, detail={
            "error": "sponsored_over_cap", "endpoint_id": named, "paid_retry": {"endpoint_id": named},
            "estimated_cost_usd": money.usd(mk.held_micro), "free_call_max_usd": money.usd(pool.call_max_micro),
            "message": f"This request can cost ${money.usd(mk.held_micro):g}; a free call covers up to "
                       f"${money.usd(pool.call_max_micro):g}. "
                       + (f"Ask for fewer results, or make a paid call: `{named}` without `:free`." if fewer
                          else paid_call(named))})
    ask = policy.CallAdmissionContext(
        org_id=caller.org_id,
        user_id=caller.user.id,
        caller_email=caller.user.email,
        owner_email=facts.owner_email,
        org_has_paid=facts.org_has_paid,
        org_created_at=caller.org.created_at,
        api_key_id=caller.api_key_id,
        endpoint_id=mk.endpoint_id,
        provider=mk.provider,
        platform=str((_catalog_endpoint_for(mk.endpoint_id) or {}).get("platform") or ""),
        funding="sponsored",
        estimate_micro=mk.held_micro,
        client_ip=call.origin.ip,
        client_asn=call.origin.asn,
        sponsor_pool=pool.id,
        route_id=facts.route,
    )
    answer = await policy.registry.sponsor_admission(ask)
    if isinstance(answer, policy.SponsorGrant):
        context.sponsorship = (ask, answer)
        return
    kind = "sponsored_unavailable" if answer.status == 503 else "sponsored_refused"
    detail = {"error": kind, "endpoint_id": named, "message": answer.message}
    if answer.scope is not None:
        detail["limit_scope"] = answer.scope
        if answer.scope in ("endpoint", "team"):
            detail["paid_retry"] = {"endpoint_id": named}
    raise AuthorizationFailed(kind, status_code=answer.status, retry_after_s=answer.retry_after_s,
                              sponsor_reason=answer.reason, detail=detail)


def _cancelling() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def finish(context: CallContext, response: UpstreamResponse | None = None) -> None:
    """Hand the grant back once: `SERVED` when the settle found a charge a paid call would have
    paid, else `FAILED`. A call cancelled before it returned (its deadline, a shutdown) is `FAILED`
    whatever the settle found: no caller gets its answer, while `cost_micro` still carries the raw
    settled cost so the extension can reconcile its budget. `response` is the call's answer, None
    when it has none."""
    sponsorship, context.sponsorship = context.sponsorship, None
    if sponsorship is None:
        _note_first(context, response, served=False)
        return
    mk = context.marketplace
    raw_cost = getattr(mk, "sponsored_cost_micro", None) if mk is not None else None
    if raw_cost is None and mk is not None and (mk.sponsored_charge_micro or 0) > 0:
        raw_cost = mk.sponsored_charge_micro
    cost = max(0, int(raw_cost or 0))
    served = (mk is not None and (mk.sponsored_charge_micro or 0) > 0 and cost > 0
              and not _cancelling())
    _note_first(context, response, served=served)
    await policy.registry.sponsor_finish(
        *sponsorship, policy.SponsorOutcome.SERVED if served else policy.SponsorOutcome.FAILED,
        cost_micro=cost)


def _note_first(context: CallContext, response: UpstreamResponse | None, *, served: bool) -> None:
    """Note the team's first free call (`first_free_call`) when this one answered: a direct call by
    its grant, a routed one by its own outcome, whichever child gave it. A provider may charge for a
    refusal of its own, which spends the grant but answers nobody, and a cancelled call answers nobody
    either."""
    if response is None or not 200 <= response.status < 400 or _cancelling():
        return
    facts = context.input.sponsored
    if facts is None or facts.route is not None:   # not a sponsored call, or a child of one
        return
    routed = next((value for name, value in response.raw_headers
                   if name.lower() == b"x-treg-route-outcome"), None)
    if served or routed in (b"hit", b"weak"):
        first_free_call.note(context.input.caller)
