"""What the catalog says about a sponsored endpoint (`policy.on_sponsor`): the sponsor that pays for
its pool, and how many sponsored calls the caller's team can still make there. The balance is asked
at most once per answer, only when the answer lists a sponsored endpoint and its caller is a known
team that can make sponsored calls (docs/context/architecture/policy-extensions.md, "In the
catalog")."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .. import call_variant, policy
from ..config import get_settings
from ..domain import money
from ..domain.catalog import store as catalog_store
from .call import sponsored as sponsored_call
from .call.sponsored import balance_context, pools_of, row_balance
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


def offered_to_everyone() -> bool:
    """Whether some pool here is open to a team whatever its signup source."""
    return forwards() and any(
        (pool.endpoints or pool.routes) and not pool.sources for pool in policy.registry.sponsor_pools)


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
          endpoint_id: str | None = None) -> dict:
    """`{left, limit, sponsored_by}` for a row its `pools` pay for: the calls left and the limit
    summed over them (None unless `balances` has numbers for every one), and the sponsor when one
    pays for them all. On the row `endpoint_id`, a pool's narrower balance for it counts instead.
    `call_max_usd`, when every pool caps one call, is the lowest cap. Only when every pool with
    calls left is paused does the row show the first reset."""
    pools = tuple(pools)
    found = [row_balance(pool, (balances or {}).get(pool.id), endpoint_id) for pool in pools]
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
        offer["unavailable_until"] = _utc(min(resets))
    return offer


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def used_up(offer: dict) -> bool:
    """The team's daily balance is exhausted."""
    return offer.get("left") == 0


def available_now(offer: dict) -> bool:
    """Offer the sponsored template unless the balance reports exhaustion or a pause."""
    return not used_up(offer) and not offer.get("unavailable_until")


def not_offered_hint(endpoint_id: str) -> str:
    return f"`{endpoint_id}` has no free calls for this request. {sponsored_call.paid_call(endpoint_id)}"


def zero_price_hint(endpoint: dict) -> str:
    """What `:free` does on an endpoint `priced_at_zero`."""
    called = call_variant.spell(endpoint["id"], call_variant.SPONSORED)
    if children := catalog_store.zero_price_children(endpoint):
        return (f"{called} asks only its tools priced at $0 ({', '.join(children)}) and is never charged; "
                f"{endpoint['id']} asks the paid ones too.")
    return f"{endpoint['id']} is priced at $0, so {called} is never charged and has no daily limit of its own."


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
    return Offers({i: terms(found, balances, i) for i, found in pools.items()})


async def total(who: Callable[[], Awaitable[Known | None]], reader: CatalogReader) -> dict:
    """The team's calls left today over every pool, `{left, limit}`, with `unavailable_until` while they
    are all paused. Both None when `who()` names no team, `unsupported` rules the request out, or the
    deployment gives no number."""
    nothing = {"left": None, "limit": None}
    if unsupported(reader) or (known := await who()) is None or unsupported(reader, known[0]):
        return nothing
    found = await policy.registry.sponsor_total(balance_context(*known))
    if found is None:
        return nothing
    answer = {"left": found.left, "limit": found.limit}
    if found.left and found.unavailable_until is not None:
        answer["unavailable_until"] = _utc(found.unavailable_until)
    return answer
