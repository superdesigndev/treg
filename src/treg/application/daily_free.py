"""What the catalog says about a sponsored endpoint (`policy.on_sponsor`): the sponsor that pays for
its pool, and how many sponsored calls the caller's team can still make there. The balance is asked
at most once per answer, only when the answer lists a sponsored endpoint and its caller is a known
team that can make sponsored calls (docs/context/architecture/policy-extensions.md, "In the
catalog")."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Container, Iterable, Mapping
from dataclasses import dataclass, field

from .. import policy
from ..config import get_settings
from ..domain.catalog import store as catalog_store
from .call import sponsored as sponsored_call
from .call.resolve import pinned_away
from .catalog_reader import CatalogReader
from .call.types import CallerSnapshot, SponsoredCall

Known = tuple[CallerSnapshot, SponsoredCall]


@dataclass(frozen=True)
class Offers:
    """`rows`: each sponsored endpoint asked about that the caller may call with `:free` ->
    `{left, limit, sponsored_by}`. `routed`: the routed endpoints asked about with such a sponsored
    provider under them that is not asked about itself. `unsupported`: why this request can never
    make a sponsored call; it is then offered nothing at all."""
    rows: dict[str, dict] = field(default_factory=dict)
    unsupported: str | None = None
    routed: tuple[str, ...] = ()


def forwards() -> bool:
    """Whether this deployment sends `:free` to its sponsored service, which then decides what it
    serves: a sponsor is registered, and `TREG_SPONSORED_FORWARD_URL` is set (an operator unsets it
    to turn daily free off)."""
    return policy.registry.offers_sponsored_calls and bool(get_settings().sponsored_forward_url)


def offered() -> bool:
    """Whether this deployment offers daily free at all: it `forwards`, and a pool opens an endpoint."""
    return forwards() and any(pool.endpoints for pool in policy.registry.sponsor_pools)


def pooled_ids() -> list[str]:
    """Every endpoint a pool opens, while this deployment offers daily free."""
    return [i for pool in policy.registry.sponsor_pools for i in pool.endpoints] if offered() else []


def is_sponsored(endpoint: dict) -> bool:
    return offered() and policy.registry.is_sponsored_endpoint(endpoint.get("id") or "")


def under_routed(endpoint: dict, shown: Container[str] = ()) -> bool:
    """A routed endpoint (`treg.<job>`) with a sponsored provider among its children that is not
    already in `shown`, the page's own rows. The routed row itself is never sponsored: a call through
    it is always paid."""
    registry = policy.registry
    return offered() and any(registry.is_sponsored_endpoint(child) and child not in shown
                             for child in endpoint.get("routed_children") or ())


def used_up(offer: dict) -> bool:
    """This team can make no sponsored call right now, so the call line goes back to the paid one."""
    return offer.get("left") == 0


def not_offered_hint(endpoint_id: str) -> str:
    return (f"{endpoint_id} is not offered with :free on this deployment for this request. "
            f"Call {endpoint_id} without :free at its listed price.")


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
    """The offers for each sponsored endpoint among `endpoint_ids`, and the routed ones among them
    with a sponsored provider under them that `endpoint_ids` does not list. `who()` is asked only
    when there is either, and none are made to a request `unsupported` rules out, nor on an endpoint
    the team's capability pins refuse (`SponsoredCall.pins`, read with the caller). `left` and
    `limit` are None when `who()` names no team or the balance has no numbers for the endpoint's
    pool, and `sponsored_by` is None for the deployment's own pool."""
    registry = policy.registry
    if not offered():
        return Offers()
    if why := unsupported(reader):
        return Offers(unsupported=why)
    asked = list(endpoint_ids)
    cat = catalog_store.load()
    pools = {i: pool for i in asked if (pool := registry.sponsor_pool(i)) is not None}
    under = {i: children for i in asked if (children := [
        child for child in (cat.by_id.get(i) or {}).get("routed_children") or ()
        if registry.is_sponsored_endpoint(child) and child not in asked])}
    if not pools and not under:
        return Offers()
    known = await who()
    if known is not None and (why := unsupported(reader, known[0])):
        return Offers(unsupported=why)
    pins = known[1].pins if known is not None else ()

    def open_to_team(endpoint_id: str) -> bool:
        return not pinned_away(cat.by_id.get(endpoint_id) or {"provider": ""}, pins)
    pools = {i: pool for i, pool in pools.items() if open_to_team(i)}
    routed = tuple(i for i, children in under.items() if any(open_to_team(child) for child in children))
    balances: Mapping[str, policy.PoolBalance] = (
        await registry.sponsor_balance(balance_context(*known)) if known is not None and pools else {})
    out = {}
    for endpoint_id, pool in pools.items():
        left = balances.get(pool.id)
        out[endpoint_id] = {"left": left.left if left else None, "limit": left.limit if left else None,
                            "sponsored_by": pool.label}
    return Offers(out, routed=routed)
