"""What the catalog says about a sponsored endpoint (`policy.on_sponsor`): the sponsor that pays for
its pool, and how many sponsored calls the caller's team can still make there. The balance is asked
at most once per answer, only when the answer lists a sponsored endpoint and its caller is a known
team that can make sponsored calls (docs/context/architecture/policy-extensions.md, "In the
catalog")."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC

from .. import call_variant, policy
from ..config import get_settings
from ..domain import money
from ..domain.catalog import store as catalog_store
from .call import sponsored as sponsored_call
from .call.resolve import pinned_away
from .catalog_reader import CatalogReader
from .call.types import CallerSnapshot, SponsoredCall

Known = tuple[CallerSnapshot, SponsoredCall]


@dataclass(frozen=True)
class Offers:
    """`rows`: each endpoint asked about that the caller may call with `:free` (`pools_of`) ->
    `{left, limit, sponsored_by}`. `unsupported`: why this request can never make a sponsored call;
    it is then offered nothing at all."""
    rows: dict[str, dict] = field(default_factory=dict)
    unsupported: str | None = None


def forwards() -> bool:
    """Whether this deployment sends `:free` to its sponsored service, which then decides what it
    serves: a sponsor is registered, and `TREG_SPONSORED_FORWARD_URL` is set (an operator unsets it
    to turn daily free off)."""
    return policy.registry.offers_sponsored_calls and bool(get_settings().sponsored_forward_url)


def offered() -> bool:
    """Whether this deployment offers daily free at all: it `forwards`, and a pool opens an endpoint
    or a route."""
    return forwards() and any(pool.endpoints or pool.routes for pool in policy.registry.sponsor_pools)


def pools_of(endpoint: dict, pins: Iterable[tuple[str, str]] = (), source: str = "") -> tuple[policy.SponsorPool, ...]:
    """The pools that pay for a sponsored call of `endpoint` by a team whose source is `source` ('' for
    none, or for a caller not known) and whose capability `pins` allow it: the one that pays for it
    (`PolicyRegistry.sponsor_pool_for`), or for a routed row those of its sponsored children
    (`sponsored.routed_children`). Empty when none does."""
    registry = policy.registry
    if endpoint.get("kind") == "routed":
        return tuple({pool.id: pool for child in sponsored_call.routed_children(endpoint, pins, source=source)
                      if (pool := registry.sponsor_pool_for(child, source=source, route=endpoint["id"]))
                      is not None}.values())
    if pinned_away(endpoint, pins):
        return ()
    pool = registry.sponsor_pool_for(endpoint.get("id") or "", source=source)
    return (pool,) if pool is not None else ()


def _any_pool(endpoint: dict) -> bool:
    """Whether some pool pays for a sponsored call of `endpoint` by some team."""
    sources = {"", *(s for pool in policy.registry.sponsor_pools for s in pool.sources or ())}
    return any(pools_of(endpoint, source=source) for source in sources)


def pooled_ids() -> list[str]:
    """Every endpoint a sponsored call by some team may name while this deployment offers daily free:
    those a pool opens on their own, and the routed rows with one under them."""
    if not offered():
        return []
    routed = [e["id"] for e in catalog_store.load().by_id.values() if e.get("kind") == "routed" and _any_pool(e)]
    return [i for pool in policy.registry.sponsor_pools for i in pool.endpoints] + routed


def is_sponsored(endpoint: dict) -> bool:
    """Whether a team with no source, and so any caller not known, may call `endpoint` with `:free`."""
    return offered() and bool(pools_of(endpoint))


def priced_at_zero(endpoint: dict) -> bool:
    """Whether `:free` on `endpoint` is served here, uncounted, because the catalog already prices it at
    $0 (a routed one: some of its children, and only those are asked). One a pool opens to some team
    stays sponsored: the sponsored service decides by the team."""
    return (catalog_store.zero_price(endpoint) or bool(catalog_store.zero_price_children(endpoint))) \
        and not (offered() and _any_pool(endpoint))


def as_route(endpoint_id: str, variant: str | None) -> bool:
    """Whether a call of `<endpoint_id>:<variant>` stays on this service as `X-Treg-Route: <variant>`
    rather than going to the sponsored service."""
    if variant != call_variant.SPONSORED:
        return call_variant.is_route(variant)
    endpoint = catalog_store.load().by_id.get(endpoint_id)
    return endpoint is not None and priced_at_zero(endpoint)


def terms(pools: Iterable[policy.SponsorPool], balances: Mapping[str, policy.PoolBalance] | None = None,
          route: str | None = None) -> dict:
    """`{left, limit, sponsored_by}` for a row its `pools` pay for: the calls left and the limit
    summed over them (None unless `balances` has numbers for every one), and the sponsor when one
    pays for them all. On the routed row `route`, a pool's narrower balance for it counts instead.
    `call_max_usd`, when every pool caps one call, is the lowest cap. Only when every pool with
    calls left is paused does the row show the first reset."""
    pools = tuple(pools)
    found = [_balance((balances or {}).get(pool.id), route) for pool in pools]
    known = all(found) and bool(found)
    labels = {pool.label for pool in pools}
    caps = [pool.call_max_micro for pool in pools if pool.call_max_micro is not None]
    offer = {"left": sum(b.left for b in found) if known else None,
             "limit": sum(b.limit for b in found) if known else None,
             "sponsored_by": next(iter(labels)) if len(labels) == 1 else None}
    if caps and len(caps) == len(pools):
        offer["call_max_usd"] = money.usd(min(caps))
    resets = [b.unavailable_until for b in found if b.left > 0] if known else []
    if resets and all(resets):
        offer["unavailable_until"] = min(resets).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return offer


def _balance(balance: policy.PoolBalance | None, route: str | None) -> policy.PoolBalance | None:
    narrow = balance.routes.get(route) if balance is not None and route is not None else None
    if narrow is None:
        return balance
    resets = (balance.unavailable_until, narrow.unavailable_until)
    return policy.PoolBalance(left=min(balance.left, narrow.left), limit=min(balance.limit, narrow.limit),
                              unavailable_until=max((t for t in resets if t is not None), default=None))


def route_of(endpoint: dict) -> str | None:
    """The routed endpoint whose narrower balances count on `endpoint`'s row: itself, when it is one."""
    return endpoint["id"] if endpoint.get("kind") == "routed" else None


def used_up(offer: dict) -> bool:
    """The team's daily balance is exhausted."""
    return offer.get("left") == 0


def available_now(offer: dict) -> bool:
    """Offer the sponsored template unless the balance reports exhaustion or a pause."""
    return not used_up(offer) and not offer.get("unavailable_until")


def not_offered_hint(endpoint_id: str) -> str:
    return (f"{endpoint_id} is not offered with :free on this deployment for this request. "
            f"Call {endpoint_id} without :free at its listed price.")


def zero_price_hint(endpoint: dict) -> str:
    """What `:free` does on an endpoint `priced_at_zero`."""
    called = call_variant.spell(endpoint["id"], call_variant.SPONSORED)
    if children := catalog_store.zero_price_children(endpoint):
        return (f"{called} asks only its tools priced at $0 ({', '.join(children)}) and is never charged; "
                f"{endpoint['id']} asks the paid ones too.")
    return f"{endpoint['id']} is priced at $0, so {called} is never charged and has no daily limit of its own."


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


def unsupported(reader: CatalogReader, caller: CallerSnapshot | None = None) -> str | None:
    """Why `reader` can never make a sponsored call here, from `caller` when known: this
    deployment does not offer them (`offered`), or `call.sponsored.unsupported`."""
    if not offered():
        return policy.SPONSOR_NOT_OFFERED.message
    return sponsored_call.unsupported(caller, end_user=reader.end_user, tags=reader.tagged)


async def offers(endpoint_ids: Iterable[str], who: Callable[[], Awaitable[Known | None]],
                 reader: CatalogReader) -> Offers:
    """The offers for each endpoint among `endpoint_ids` a sponsored call may name (`pools_of`).
    `who()` is asked only when there is one, and none are made to a request `unsupported` rules out,
    nor on an endpoint the team's capability pins refuse (`SponsoredCall.pins`, read with the
    caller). The numbers are `terms`', None when `who()` names no team."""
    if not offered():
        return Offers()
    if why := unsupported(reader):
        return Offers(unsupported=why)
    cat = catalog_store.load()
    asked = {i: ep for i in endpoint_ids if (ep := cat.by_id.get(i)) is not None and _any_pool(ep)}
    if not asked:
        return Offers()
    known = await who()
    if known is not None and (why := unsupported(reader, known[0])):
        return Offers(unsupported=why)
    pins, source = (known[1].pins, known[1].source) if known is not None else ((), "")
    pools = {i: found for i, ep in asked.items() if (found := pools_of(ep, pins, source))}
    balances: Mapping[str, policy.PoolBalance] = (
        await policy.registry.sponsor_balance(balance_context(*known)) if known is not None and pools else {})
    return Offers({i: terms(found, balances, route_of(asked[i])) for i, found in pools.items()})
