"""A trial-pool call's place in its team's daily allowance (money.md "Trial pools").

A trial provider (fx.yaml `kind: treg_trial`) is served on treg's own free-tier key at $0, so the
price is no brake and the allowance is. A call takes its place before any reserve path (hold,
allowance counter or holdless) and before a byte goes upstream; the place is kept only when the
provider answered 2xx, and every other ending gives it back. A place whose return fails, or a call
that crashes in between, stays taken until 00:00 UTC: the error falls on the side of the shared
vendor quota.
"""

import logging

from ...domain.catalog import store as catalog_store
from ...domain.governance import trial_usage
from ...domain.identity.access import Caller
from ...infra.db import session_maker
from ...timeutil import utcnow_naive
from .reserve import _limit_check_unavailable
from .resolve import MarketplaceCall
from .types import ReservationFailed

log = logging.getLogger("treg.trial")


def _allowance(mk: MarketplaceCall) -> int | None:
    """The team's daily allowance for this call, or None when the call is outside every trial: a
    provider with no trial pool, or a free catalog tool, which consumes no vendor credit."""
    catalog = catalog_store.load()
    allowance = catalog.trial_pools.get(mk.provider)
    if not allowance:
        return None
    endpoint = catalog.by_id.get(mk.endpoint_id) or {}
    if (endpoint.get("cost") or {}).get("type") == "free":
        return None
    return allowance


async def take_place(mk: MarketplaceCall, caller: Caller) -> None:
    """Take this call's place in the team's trial of `mk.provider` today, or refuse it.

    FAIL-CLOSED: the quota being protected is the shared vendor key, and serving blind when the
    allowance cannot be read is how the pool dies for everyone."""
    allowance = _allowance(mk)
    if allowance is None or mk.trial_place is not None:
        return
    day = utcnow_naive().date().isoformat()
    try:
        async with session_maker() as db:
            admitted = await trial_usage.take(db, caller.org_id, mk.provider, day, allowance)
            used = None if admitted else await trial_usage.used(db, caller.org_id, mk.provider, day)
            await db.commit()
    except Exception as exc:  # cannot verify the pool ⇒ do not drain it
        raise _limit_check_unavailable(
            "trial_allowance", "trial_allowance_unavailable", caller.org_id, exc,
            subject=f"provider={mk.provider}", detail=(
                f"cannot verify today's {mk.provider} trial usage right now — retry shortly, or "
                "use your own key: treg connections connect")) from exc
    if not admitted:
        raise ReservationFailed("trial_allowance_reached", status_code=429, detail={
            "error": "trial_allowance_reached", "provider": mk.provider,
            "allowance_per_day": allowance, "used_today": int(used or 0),
            "message": (f"this team has used its free {mk.provider} trial for today "
                        f"({used} of {allowance} calls, counting calls still running). It resets "
                        f"at 00:00 UTC — or connect your own {mk.provider} key for unmetered calls "
                        "at your plan's limits: treg connections connect"),
        })
    mk.trial_place = (caller.org_id, mk.provider, day)


def keeps_place(status_code: int | None, *, cached_hit: bool = False) -> bool:
    """A place is kept only for an answer the provider served 2xx; an archive hit never reached
    the provider."""
    return status_code is not None and 200 <= status_code < 300 and not cached_hit


async def finish_place(mk: MarketplaceCall | None, *, keep: bool) -> None:
    """Keep or give back the call's place, once. Never raises: the caller already has their
    answer, and a place that cannot be returned only costs the team one trial call today."""
    if mk is None:
        return
    place, mk.trial_place = mk.trial_place, None
    if place is None or keep:
        return
    try:
        async with session_maker() as db:
            await trial_usage.give_back(db, *place)
            await db.commit()
    except Exception:
        log.error("trial place return failed for org %s / %s on %s", *place, exc_info=True)
