"""Per-member usage policy shared by call and run surfaces."""

import logging
from datetime import date, datetime

from sqlalchemy import case, func, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlmodel import select

from ...infra.day_counter import newer_day
from ...models import CallRecord, Membership, RunRecord
from ...timeutil import utcnow_naive
from ..identity.access import Caller

log = logging.getLogger("treg.usage")


class UsagePolicyError(Exception):
    """A member exhausted their configured daily usage allowance."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def day_start_utc(now: datetime | None = None) -> datetime:
    """Midnight (00:00) of the current UTC day (of `now`'s, when given), naive — matches how
    *Record.created_at is stored."""
    return (now or utcnow_naive()).replace(hour=0, minute=0, second=0, microsecond=0)


async def count_today(db: AsyncSession, org_id: int | None, user_email: str,
                      now: datetime | None = None) -> int:
    """How many usage events this user has produced in this org since midnight UTC, from the JOURNAL:
    proxy calls + local-run grants (both `CallRecord`) plus server runs (`RunRecord`).

    NOT the cap's number and NOT on the call path. This is what `seed_counter` copies when a cap is
    first set; the gate itself reads `Membership.calls_today` (`take_daily_slot`), and the pages
    read the usage rollup. Two range COUNTs over `(org_id, user_email, created_at)` - O(this
    member's rows today), too slow for a page a busy member reloads.
    """
    since = day_start_utc(now)
    calls = (await db.execute(select(func.count()).select_from(CallRecord).where(
        CallRecord.org_id == org_id, CallRecord.user_email == user_email, CallRecord.created_at >= since,
    ))).scalar_one()
    runs = (await db.execute(select(func.count()).select_from(RunRecord).where(
        RunRecord.org_id == org_id, RunRecord.user_email == user_email, RunRecord.created_at >= since,
    ))).scalar_one()
    return calls + runs


async def take_daily_slot(db: AsyncSession | AsyncConnection, membership_id: int, cap: int,
                          today: date | None = None) -> bool:
    """Admit one usage event against the member's cap, or say no. ONE conditional UPDATE.

    The WHERE is the check and the SET is the count, so N concurrent calls cannot each read a
    compliant figure and together overshoot - the same idiom as `money.reserve`. The first event
    of a new UTC day resets the counter to 1 instead of adding to yesterday. An event that waited
    for the row past midnight and finds the new day's count is admitted and leaves that count as it
    is: it belongs to the day that ended. A refused event is not
    counted: the counter is "admitted today", so a capped member hammering the gate reads exactly
    `cap`, not a runaway number. Does not commit; the caller's transaction owns it. A busy member's
    row is a lock every one of their calls queues on, so the call gate runs this on an autocommit
    connection, where the lock lasts only as long as the statement.
    """
    today = today or utcnow_naive().date()
    # "Used today" is the counter only if it belongs to today; a stale or never-set day is 0. The
    # same expression gates and counts, so a cap of 0 refuses even the day's first event.
    used_today = case((Membership.calls_today_day == today, Membership.calls_today), else_=0)
    newer = newer_day(Membership.calls_today_day, today)
    result = await db.execute(
        update(Membership)
        .where(Membership.id == membership_id, used_today < cap)
        .values(
            calls_today=case((newer, Membership.calls_today), else_=used_today + 1),
            calls_today_day=case((newer, Membership.calls_today_day), else_=today))
    )
    return result.rowcount == 1


async def return_daily_slot(db: AsyncSession, membership_id: int, day: date) -> None:
    """Give back one slot `take_daily_slot` admitted on `day`, for a call a later gate refused
    before anything was spent. The counter moves only while it still counts `day`: a refusal after
    midnight never takes a slot from the new day. Never below 0. Does not commit."""
    await db.execute(
        update(Membership)
        .where(Membership.id == membership_id, Membership.calls_today_day == day,
               Membership.calls_today > 0)
        .values(calls_today=Membership.calls_today - 1)
    )


async def seed_counter(db: AsyncSession, membership: Membership, user_email: str) -> None:
    """Start the counter from today's journal - called when a cap is set on a member who was
    unlimited until now. Only capped members are counted on the call path, so without this a
    member who already made 50k calls today would get a fresh allowance the moment they were capped.
    One journal count, at cap-setting time, never per call."""
    now = utcnow_naive()
    membership.calls_today = await count_today(db, membership.org_id, user_email, now)
    membership.calls_today_day = now.date()


async def enforce_daily_cap(caller: Caller, db: AsyncSession | AsyncConnection) -> date | None:
    """Refuse a call/run once the caller has used their per-user daily cap for this org. `-1` (the
    default) = unlimited, so unmetered members pay ZERO extra queries.

    One conditional UPDATE of the member's row (`take_daily_slot`), exact under concurrency. Fails
    OPEN if that statement cannot run: a cap is a courtesy limit an admin set on a colleague, and
    the database being unavailable is not the colleague's fault - the money gates behind this one
    are the ones that fail closed. A refusal the UPDATE already decided stands even if reading the
    count for its message fails.

    Returns the UTC day the slot was taken on, for `return_daily_slot`; None when none was taken.
    """
    cap = caller.membership.daily_call_cap
    if cap < 0:
        return None
    today = utcnow_naive().date()
    try:
        admitted = await take_daily_slot(db, caller.membership.id, cap, today)
    except Exception as exc:  # noqa: BLE001 - fail open, see docstring
        log.warning("daily-cap check failed for membership %s: %s", caller.membership.id, exc)
        return None
    if not admitted:
        try:
            used = (await db.execute(
                select(Membership.calls_today).where(Membership.id == caller.membership.id))).scalar() or 0
        except Exception as exc:
            log.warning("daily-cap count read failed for membership %s: %s", caller.membership.id, exc)
            raise UsagePolicyError(
                f"daily usage limit reached ({cap}/day) — ask an admin to raise your cap") from exc
        raise UsagePolicyError(
            f"daily usage limit reached ({used}/{cap}) — ask an admin to raise your cap")
    return today
