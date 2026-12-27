"""Overflow — the child cycle.

When treg's OWN account for a provider fails a tier-4 call (a balance/quota signature, a burst-429
that smoothing could not absorb, a connect error), serve the SAME vendor endpoint through a
treg-owned aggregator account: reserve a child hold (own id `{call_ref}:overflow`) → one aggregator
run, no DB open → settle the child at the aggregator's real price (0% markup), then correct the
day's spend → return the vendor's body from the aggregator's envelope, disclosed via
`X-Treg-Served-Via`. One hop: an aggregator that fails is data (child released, aggregator marked
unhealthy 15 min, typed 503 with alternatives), never a second aggregator. An aggregator's own
per-request refusal (`contract`) is request-scoped: child released, nothing charged, no mark; the
vendor's own answer stands, or - when the ladder skipped the direct attempt - the typed 503 names
the refusal.

Shadow mode (`overflow_mode=shadow`): everything except the child hold and the answer — the
aggregator is called, status/shape/cost logged and the spend recorded (treg pays the probe, bounded
by the daily budget), and the caller still gets the vendor's own error, charged nothing.

Never on: tiers 1/2, a caller-caused 4xx, a timeout, a non-idempotent method (PUT/PATCH/DELETE), an
org that opted out (step F), or a route the worker has not enabled.
"""

from __future__ import annotations

from datetime import timedelta
from collections.abc import Awaitable, Callable
import asyncio
import json
import logging
from dataclasses import dataclass, replace

import httpx

from ... import audit
from ...config import get_settings
from ...domain.capacity import marks as capacity_marks
from ...domain.capacity import signatures as capacity_signatures
from ...domain.capacity.routes_view import view as routes_view
from ...domain.capacity.verify import shape
from ...domain.capacity.view import view as capacity_view
from ...domain.catalog import store as catalog_store
from ...infra.upstream.aggregators import (AGGREGATOR_SIDE, VENDOR_DRY, VENDOR_REFUSAL,
                                            AggregatorRequest, AggregatorResult, by_name,
                                            with_vendor_verdict)
from ...timeutil import utcnow_naive
from . import overflow_budget, suppression_answer, suppression_paid
from .resolve import MarketplaceCall
from .reserve import _platform_reserve, enforce_cost_ceiling
from .settle import _platform_settle
from .types import CallFailure, UpstreamResponse

log = logging.getLogger("treg.overflow")

AGGREGATOR_UNHEALTHY_S = 15 * 60
OVERFLOW_METHODS = frozenset({"GET", "HEAD", "POST"})  # a POST lookup with a buffered body is re-sendable
POLL_MAX = 10
POLL_WAIT_S = 1.5


@dataclass
class OverflowOutcome:
    served: bool                       # the caller gets the child's answer
    response: UpstreamResponse | None  # when served
    body: bytes = b""
    charged_micro: int = 0
    observed_micro: int | None = None
    aggregator: str = ""
    failure: CallFailure | None = None  # on-mode: the typed 503 to raise instead of the vendor error
    note: str = ""
    # The aggregator relayed the vendor's own answer (served, or the vendor's refusal or empty
    # account): the vendor was asked, whatever the caller gets.
    vendor_answered: bool = False
    # Enforce mode: rows of opted-out people cut from the served answer.
    removed: int = 0
    # Enforce mode: `failure` withholds the vendor's answer itself, so it stands whatever refusal
    # the caller would otherwise get.
    withheld: bool = False


def _trigger(mk: MarketplaceCall, status: int, headers, body: bytes) -> str | None:
    """Why this call may overflow, or None. Only treg-side failures qualify (plan §4.1)."""
    if status == 401:
        return None
    signal = capacity_signatures.classify(mk.provider, status, headers, body[:4096])
    if signal is None:
        return None
    if capacity_signatures.is_exhausting(signal):
        return signal.kind
    if signal.kind == "burst":
        return "burst"
    return None


async def _send(client: httpx.AsyncClient, req: AggregatorRequest) -> httpx.Response:
    """One HTTP exchange with the aggregator. A seam: tests replace it; production uses the shared
    upstream client (same timeouts as a direct relay)."""
    return await client.request(req.method, req.url, headers=req.headers, json=req.json)


async def _run(client: httpx.AsyncClient, aggregator: str, route, key: str, query, body: bytes | None,
               path_params: dict | None, budget: overflow_budget.BudgetClaim | None = None,
               before_outbound: Callable[[], Awaitable[None]] | None = None) -> AggregatorResult:
    adapter = by_name(aggregator)
    req = adapter.build(route, key, query, body, path_params)
    if before_outbound is not None:
        await before_outbound()
    if budget is not None:
        budget.outbound = True
    r = await _send(client, req)
    res = adapter.parse(r.status_code, r.content)
    polls = 0
    while res.failure == "pending" and res.poll_url and polls < POLL_MAX:
        await asyncio.sleep(POLL_WAIT_S)
        polls += 1
        pr = await _send(client, AggregatorRequest("GET", res.poll_url, {"Authorization": f"Bearer {key}"}, {}))
        res = adapter.parse(pr.status_code, pr.content)
    return res


def _child(mk: MarketplaceCall, route) -> MarketplaceCall:
    agg = int(route.agg_price_micro or 0)
    # The child settles against ITS price: an aggregator that reports no cost settles at the
    # aggregator reserve, never at the parent's direct price or table ceiling.
    return replace(mk, tier="platform-overflow", call_id=None, estimate_micro=agg, worst_case_micro=0,
                   holdless=False, holdless_tags=None, overflow_hold_possible=False,
                   trial_place=None,
                   cost_type="per_call" if route.agg_unit == "call" else "per_result",
                   unit_micro=agg,
                   settlement_basis={"when": "response", "amount": {"kind": "observed"},
                                     "fallback_micro": agg, "reserve_micro": agg})


def _response(res: AggregatorResult) -> UpstreamResponse:
    async def _one():
        yield res.upstream_body

    async def _closed():
        return None

    raw = [(b"content-length", str(len(res.upstream_body)).encode()),
           (b"content-type", b"application/json")]
    return UpstreamResponse(int(res.upstream_status or 200), tuple(raw), _one(), _closed)


def _capacity_503(mk: MarketplaceCall, aggregator: str, why: str) -> CallFailure:
    from .resolve import _capability_alternatives, _catalog_endpoint_for
    ep = _catalog_endpoint_for(mk.endpoint_id) or {"id": mk.endpoint_id}
    alts = _capability_alternatives(ep)
    return CallFailure("provider_capacity", status_code=503, detail={
        "error": "provider_capacity_unavailable", "provider": mk.provider, "endpoint_id": mk.endpoint_id,
        "resets_at": None, "alternatives": [ln.strip() for ln in alts[1:]],
        "message": (f"treg's own {mk.provider} account is out and the overflow relay ({aggregator}) "
                    f"could not serve {mk.endpoint_id} ({why}); nothing was charged.\n"
                    f"  use your own key: treg secret add {mk.provider} --env-var "
                    f"{mk.provider.upper().replace('-', '_')}_API_KEY\n" + "\n".join(alts)),
    })


async def _maybe_overflow_attempt(
    *, mk: MarketplaceCall, caller, meta, call_ref: str, status: int, headers, body: bytes,
    method: str, query_items: list[tuple[str, str]], caller_body: bytes, client: httpx.AsyncClient,
    audit_client: str = "", force_trigger: str | None = None,
    reserved: list[MarketplaceCall],
    claims: list[overflow_budget.BudgetClaim],
    before_outbound: Callable[[], Awaitable[None]] | None = None,
) -> OverflowOutcome | None:
    """After the primary's settle released — or, with `force_trigger`, INSTEAD of a direct attempt
    the resolver already knows would 402 (`mk.skip_direct`). None = nothing to do (the vendor's
    answer stands)."""
    settings = get_settings()
    mode = settings.overflow_mode
    if mode == "off" or mk.tier != "platform" or method.upper() not in OVERFLOW_METHODS:
        return None
    if getattr(caller.org, "platform_overflow_disabled", False):
        return None  # the team opted out: never contact an aggregator on its behalf
    why = force_trigger or _trigger(mk, status, headers, body)
    if why is None:
        return None
    routes = routes_view.for_endpoint(mk.endpoint_id)
    routes = [r for r in routes if settings.overflow_key_for(r.aggregator)
              and not capacity_view.is_exhausted(f"overflow:{r.aggregator}")
              and not capacity_view.is_exhausted(f"overflow:{r.aggregator}:{mk.provider}")]
    if not routes:
        return None
    route = routes[0]
    aggregator = route.aggregator
    key = settings.overflow_key_for(aggregator) or ""
    price = int(route.agg_price_micro or 0)
    child = _child(mk, route)
    # The child's own reserve checks the caller's ceiling too, but only after the budget claim:
    # checked before it, a call that cannot be served never writes that shared row.
    ceiling = (lambda: enforce_cost_ceiling(child)) if mode == "on" else None
    # Claimed before any network call; closed by `maybe_overflow`.
    budget = await overflow_budget.take(aggregator, price, int(mk.estimate_micro or 0),
                                        settings.overflow_daily_budget_micro,
                                        before_claim=ceiling)
    if budget is None:
        return None
    claims.append(budget)
    query = [(k, v) for k, v in query_items if k not in mk.consumed]
    path_params = {k: v for k, v in query_items if k in mk.consumed}
    if mode == "on":
        # Child hold: own id, same call_ref family. Insufficient balance here is the normal 402.
        # Marked first: a cancel can land after the reserve commits but before it returns.
        mk.overflow_hold_possible = True
        await _platform_reserve(child, caller, meta=meta, call_ref=f"{call_ref}:overflow")
        reserved.append(child)
    res: AggregatorResult | None = None
    try:
        res = await _run(
            client, aggregator, route, key, query, caller_body or None, path_params, budget,
            before_outbound,
        )
    except httpx.RequestError as exc:
        res = AggregatorResult(None, b"", None, "malformed", f"{type(exc).__name__}: {exc}")
    res = with_vendor_verdict(res, mk.provider)
    budget.actual_micro = int(res.cost_micro) if res.cost_micro is not None else None
    delta = (budget.actual_micro - budget.direct_micro
             if budget.actual_micro is not None else None)
    if res.failure in AGGREGATOR_SIDE or res.failure in (VENDOR_DRY, VENDOR_REFUSAL):
        why_agg = res.failure
        # The aggregator's key or account being out is out for everyone. Everything else is scoped
        # to THIS vendor: its account for the vendor being dry, a vendor-specific refusal, and a
        # `malformed` answer too - a 5xx or transport timeout on one vendor's relay must not take
        # every other provider's fallback offline. A dead aggregator host still ends up marked, one
        # provider at a time.
        mark_key = (f"overflow:{aggregator}" if res.failure in ("aggregator_auth", "aggregator_balance")
                    else f"overflow:{aggregator}:{mk.provider}")
        await capacity_marks.strike(
            mark_key, endpoint_id=None, kind="balance", immediate=True,
            resets_at=utcnow_naive().replace(microsecond=0) + timedelta(seconds=AGGREGATOR_UNHEALTHY_S),
            note=f"{why_agg}: {res.detail[:80]}")
        capacity_view.invalidate()
        if mode == "on":
            await _platform_settle(child, None, reason=f"overflow_{why_agg[:24]}")
        log.warning("overflow via %s failed for %s: %s %s", aggregator, mk.endpoint_id, why_agg, res.detail)
        _audit_child(mk, child, caller, meta, call_ref, aggregator, res, charged=0, client=audit_client, note=why_agg)
        return OverflowOutcome(False, None, aggregator=aggregator, note=why_agg,
                               failure=_capacity_503(mk, aggregator, why_agg) if mode == "on" else None,
                               vendor_answered=res.failure in (VENDOR_DRY, VENDOR_REFUSAL))
    if res.failure == "contract" or res.failure == "pending":
        # The aggregator's own per-request refusal (no vendor call, no charge, no strike): this route
        # is wrong for this call. The vendor's own answer stands when there is one; on the skip-direct
        # ladder there is none, so the caller gets treg's typed 503 naming the relay's refusal - never
        # the aggregator's envelope dressed up as the vendor's answer. Worth a log line either way:
        # verify should have caught it.
        if mode == "on":
            await _platform_settle(child, None, reason="overflow_contract")
        log.warning("overflow via %s refused %s: %s", aggregator, mk.endpoint_id, res.detail)
        _audit_child(mk, child, caller, meta, call_ref, aggregator, res, charged=0, client=audit_client, note=res.failure)
        failure = None
        if mode == "on" and force_trigger is not None:
            failure = _capacity_503(mk, aggregator, f"{res.failure}: it refused the request itself, "
                                                    f"{res.detail or 'no detail'}")
        return OverflowOutcome(False, None, aggregator=aggregator, note=res.failure, failure=failure)
    # The vendor answered through the aggregator.
    if mode == "shadow":
        try:
            body_shape = json.dumps(shape(json.loads(res.upstream_body)), sort_keys=True)[:400]
        except ValueError:
            body_shape = "non-json"
        log.info("overflow SHADOW %s via %s: vendor %s direct→%s relay, cost %s, delta %s, shape %s",
                 mk.endpoint_id, aggregator, status, res.upstream_status, res.cost_micro, delta, body_shape)
        _audit_child(mk, child, caller, meta, call_ref, aggregator, res, charged=0, client=audit_client, note="shadow")
        return OverflowOutcome(False, None, aggregator=aggregator, note="shadow")
    served = res.upstream_body
    removed = 0
    endpoint = catalog_store.load().by_id.get(mk.endpoint_id)
    if 200 <= int(res.upstream_status or 200) < 300 and suppression_answer.enforcing(endpoint):
        # Enforce mode: the aggregator's answer is checked like a direct one, before the child's
        # settle. A withheld answer releases the child; the spend is still recorded once, by the
        # budget claim's close.
        try:
            checked = await suppression_answer.check_answer(
                endpoint, res.upstream_body, content_type="application/json", content_encoding="",
                own_key=False)
        except CallFailure as exc:
            await _platform_settle(child, None, reason=f"overflow_{exc.kind}"[:40])
            _audit_child(mk, child, caller, meta, call_ref, aggregator, res, charged=0, client=audit_client,
                         note=exc.kind, forget_request=True)
            if exc.kind in suppression_answer.REFUSALS:
                await suppression_paid.note(caller.org_id, mk.endpoint_id, mk.params_hash,
                                            remember=exc.kind == "opted_out_answer")
            return OverflowOutcome(False, None, aggregator=aggregator, note=exc.kind, failure=exc,
                                   vendor_answered=True, withheld=True)
        served, removed = checked.body, checked.removed
    charged, observed = await _platform_settle(
        child, int(res.upstream_status or 200), res.upstream_body,
        observed_override=res.cost_micro,
        overflow_via=aggregator if res.cost_micro is not None else None)
    response = _response(replace(res, upstream_body=served) if served is not res.upstream_body else res)
    _audit_child(mk, child, caller, meta, call_ref, aggregator, res, charged=charged, client=audit_client)
    return OverflowOutcome(True, response, served, charged, observed, aggregator,
                           vendor_answered=True, removed=removed)


async def maybe_overflow(
    *, mk: MarketplaceCall, caller, meta, call_ref: str, status: int, headers, body: bytes,
    method: str, query_items: list[tuple[str, str]], caller_body: bytes, client: httpx.AsyncClient,
    audit_client: str = "", force_trigger: str | None = None,
    before_outbound: Callable[[], Awaitable[None]] | None = None,
) -> OverflowOutcome | None:
    """Run one optional overflow attempt without letting its infrastructure replace the caller's
    existing vendor answer. A skip-direct caller interprets None as its original capacity 503."""
    reserved: list[MarketplaceCall] = []
    claims: list[overflow_budget.BudgetClaim] = []
    try:
        return await _maybe_overflow_attempt(
            mk=mk, caller=caller, meta=meta, call_ref=call_ref, status=status, headers=headers,
            body=body, method=method, query_items=query_items, caller_body=caller_body,
            client=client, audit_client=audit_client, force_trigger=force_trigger,
            reserved=reserved, claims=claims,
            before_outbound=before_outbound,
        )
    except CallFailure:
        if reserved:
            await _platform_settle(reserved[0], None, reason="overflow_admission_refused")
        raise
    except Exception:
        log.exception("overflow attempt crashed for %s", mk.endpoint_id)
        if reserved:
            await _platform_settle(reserved[0], None, reason="overflow_crashed")
        return None
    finally:
        # After the child's settle, and on every path: a cancelled one included.
        for claim in claims:
            overflow_budget.close(claim)


def _audit_child(mk: MarketplaceCall, child: MarketplaceCall, caller, meta, call_ref: str, aggregator: str,
                 res: AggregatorResult, *, charged: int, client: str, note: str = "",
                 forget_request: bool = False) -> None:
    """The child's own audit row: same call_ref as the primary, credential_tier platform-overflow,
    provider = the vendor. Fire-and-forget like every audit row. `forget_request` (an answer
    withheld for the opt-out list) keeps no params hash."""
    audit.record_call(
        org_id=child.tool.org_id, user_email=child.tool.owner, tool_name=mk.endpoint_id,
        method="OVERFLOW", path=f"overflow:{aggregator}/{child.tool.name}",
        status_code=int(res.upstream_status or 0), client=client,
        api_key_id=caller.api_key_id, api_key_name=caller.api_key_name,
        api_key_prefix=caller.api_key_prefix,
        telemetry={"call_ref": call_ref, "end_user_id": meta.end_user_id,
                   "endpoint_id": mk.endpoint_id, "provider": mk.provider,
                   "credential_tier": "platform-overflow", "cost_estimated_micro": child.estimate_micro,
                   "cost_observed_micro": res.cost_micro, "cost_charged_micro": charged,
                   "response_bytes": len(res.upstream_body),
                   **({} if forget_request else {"params_hash": mk.params_hash}),
                   **({"error_response": f"treg overflow: {note}"} if note else {})})
