"""A trial-pool call's place in its team's daily allowance (money.md "Trial pools").

A trial provider (fx.yaml `kind: treg_trial`) is served on treg's own free-tier key at $0, so the
price is no brake and the allowance is. A call takes its place before any reserve path (hold,
allowance counter or holdless) and before a byte goes upstream; the place is kept only when the
provider answered 2xx, and every other ending gives it back. A place whose return fails, or a call
that crashes in between, stays taken until 00:00 UTC: the error falls on the side of the shared
vendor quota.

The counter's database work is bounded: in each process one take or return at a time per team and
provider checks out a connection (the others wait in memory: a take up to `_TURN_WAIT_S`, a return
until its turn, since it must land), and every statement waits for the row at most its lock timeout, so one team hammering its trial cannot park the
shared API pool's connections on its row.
"""

import asyncio
import contextlib
import logging
import weakref

from ...domain.catalog import store as catalog_store
from ...domain.governance import trial_usage
from ...domain.identity.access import Caller
from ...infra.db import session_maker
from ...timeutil import utcnow_naive
from .reserve import _limit_check_unavailable
from .resolve import MarketplaceCall
from .types import ReservationFailed, TrialPlace

log = logging.getLogger("treg.trial")

_TURN_WAIT_S = 1.0
_TAKE_LOCK_TIMEOUT_MS = 500
_GIVE_BACK_LOCK_TIMEOUT_MS = 2_000

# Takes and returns that outlive a cancelled caller; referenced here until they finish.
_detached: set[asyncio.Future] = set()


def _detach(coro) -> asyncio.Future:
    task = asyncio.ensure_future(coro)
    _detached.add(task)
    task.add_done_callback(_detached.discard)
    return task


# Per event loop, so a test's fresh loop never meets another loop's lock.
_turns: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


@contextlib.asynccontextmanager
async def _turn(org_id: int, provider: str, *, wait_s: float | None):
    """This process's one turn at the team's trial row for `provider`, waited for at most
    `wait_s` (TimeoutError past it; None waits as long as it takes)."""
    table = _turns.setdefault(asyncio.get_running_loop(), {})
    key = (org_id, provider)
    entry = table.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with asyncio.timeout(wait_s):
            await entry[0].acquire()
        try:
            yield
        finally:
            entry[0].release()
    finally:
        entry[1] -= 1
        if not entry[1]:
            table.pop(key, None)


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


async def _take(org_id: int, provider: str, day: str, allowance: int) -> tuple[bool, int | None]:
    async with _turn(org_id, provider, wait_s=_TURN_WAIT_S), session_maker() as db:
        admitted = await trial_usage.take(db, org_id, provider, day, allowance,
                                          lock_timeout_ms=_TAKE_LOCK_TIMEOUT_MS)
        used = None if admitted else await trial_usage.used(db, org_id, provider, day)
        await db.commit()
    return admitted, used


async def _return_if_taken(take: asyncio.Future, place: TrialPlace) -> None:
    """The cancelled caller's take, once it is known: a place it committed goes back."""
    try:
        admitted, _ = await take
    except BaseException:  # noqa: BLE001 - a take that failed committed nothing
        return
    if admitted:
        await _give_back(place)


async def take_place(mk: MarketplaceCall, caller: Caller) -> None:
    """Take this call's place in the team's trial of `mk.provider` today, or refuse it.

    FAIL-CLOSED: the quota being protected is the shared vendor key, and serving blind when the
    allowance cannot be read is how the pool dies for everyone. The take runs in its own task so a
    cancelled caller cannot split its commit from `mk.trial_place`: whatever the take committed,
    the task that owns it returns it."""
    allowance = _allowance(mk)
    if allowance is None or mk.trial_place is not None:
        return
    taken_at = utcnow_naive()
    day = taken_at.date().isoformat()
    place = TrialPlace(caller.org_id, mk.provider, day, taken_at)
    take = _detach(_take(caller.org_id, mk.provider, day, allowance))
    try:
        admitted, used = await asyncio.shield(take)
    except asyncio.CancelledError:
        _detach(_return_if_taken(take, place))
        raise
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
    mk.trial_place = place


def keeps_place(status_code: int | None, *, cached_hit: bool = False) -> bool:
    """A place is kept only for an answer the provider served 2xx; an archive hit never reached
    the provider."""
    return status_code is not None and 200 <= status_code < 300 and not cached_hit


async def _give_back(place: TrialPlace) -> None:
    try:
        async with _turn(place.org_id, place.provider, wait_s=None), session_maker() as db:
            await trial_usage.give_back(db, place.org_id, place.provider, place.day,
                                        taken_at=place.taken_at,
                                        lock_timeout_ms=_GIVE_BACK_LOCK_TIMEOUT_MS)
            await db.commit()
    except Exception:
        log.error("trial place return failed for org %s / %s on %s", place.org_id,
                  place.provider, place.day, exc_info=True)


async def finish_place(mk: MarketplaceCall | None, *, keep: bool) -> None:
    """Keep or give back the call's place, once. Never raises an error: the caller already has
    their answer, and a place that cannot be returned only costs the team one trial call today.
    The return runs in its own task, which owns the place from the moment `mk` lets go of it, so
    a cancellation here propagates without stopping the return or letting it run twice."""
    if mk is None:
        return
    place, mk.trial_place = mk.trial_place, None
    if place is None or keep:
        return
    await asyncio.shield(_detach(_give_back(place)))
