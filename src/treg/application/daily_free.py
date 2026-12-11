"""What the catalog says about a sponsored endpoint (`policy.on_sponsor`): the sponsor that pays for
its pool, and how many sponsored calls the caller's team has left there today. The balance is asked
at most once per answer, only when the answer lists a sponsored endpoint and its caller is a known
team that can make sponsored calls (docs/context/architecture/policy-extensions.md, "In the
catalog")."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Container, Iterable, Mapping
from dataclasses import dataclass, field

from .. import policy
from ..config import get_settings
from .call import sponsored as sponsored_call
from .call.intake import META_HEADER
from .call.resolve import END_USER_HEADER
from .call.types import CallerSnapshot, SponsoredCall

Known = tuple[CallerSnapshot, SponsoredCall]


@dataclass(frozen=True)
class Offers:
    """`rows`: each sponsored endpoint asked about -> `{left, limit, sponsored_by}`. `unsupported`:
    why this request can never make a sponsored call; it is then offered nothing at all."""
    rows: dict[str, dict] = field(default_factory=dict)
    unsupported: str | None = None


def offered() -> bool:
    """Whether this deployment offers daily free at all: a pool that opens an endpoint, and a
    sponsored service to forward `:free` to (`TREG_SPONSORED_FORWARD_URL`, which an operator unsets
    to turn daily free off)."""
    registry = policy.registry
    return (registry.offers_sponsored_calls and any(pool.endpoints for pool in registry.sponsor_pools)
            and bool(get_settings().sponsored_forward_url))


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
    """This team has no sponsored calls left today, so the call line goes back to the paid one."""
    return offer.get("left") == 0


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


def unsupported(headers: Mapping[str, str], caller: CallerSnapshot | None = None) -> str | None:
    """Why a request with these headers can never make a sponsored call here, from `caller` when
    known: this deployment does not offer them (`offered`), or `call.sponsored.unsupported`."""
    if not offered():
        return policy.SPONSOR_NOT_OFFERED.message
    named = {k.lower(): v for k, v in headers.items()}
    return sponsored_call.unsupported(caller, end_user=END_USER_HEADER.lower() in named,
                                      tags=bool(str(named.get(META_HEADER) or "").strip()))


async def offers(endpoint_ids: Iterable[str], who: Callable[[], Awaitable[Known | None]],
                 headers: Mapping[str, str]) -> Offers:
    """The offers for each sponsored endpoint among `endpoint_ids`. `who()` is asked only when there
    is one, and none are made to a request `unsupported` rules out. `left` and `limit` are None when
    `who()` names no team or the balance has no numbers for the endpoint's pool, and `sponsored_by`
    is None for the deployment's own pool."""
    registry = policy.registry
    if not offered():
        return Offers()
    if why := unsupported(headers):
        return Offers(unsupported=why)
    pools = {i: pool for i in endpoint_ids if (pool := registry.sponsor_pool(i)) is not None}
    if not pools:
        return Offers()
    known = await who()
    if known is not None and (why := unsupported(headers, known[0])):
        return Offers(unsupported=why)
    balances: Mapping[str, policy.PoolBalance] = (
        await registry.sponsor_balance(balance_context(*known)) if known is not None else {})
    out = {}
    for endpoint_id, pool in pools.items():
        left = balances.get(pool.id)
        out[endpoint_id] = {"left": left.left if left else None, "limit": left.limit if left else None,
                            "sponsored_by": pool.label}
    return Offers(out)
