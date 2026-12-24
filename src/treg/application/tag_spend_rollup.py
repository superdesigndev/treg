"""Roll closed UTC days of settled `TagSpend` into `TagSpendDay` (the `treg-worker tagspend rollup`
cron), so a monthly tag cap reads a row per day instead of every tag row of the month.

A day is rolled up only once no row stamped in it can still commit. A settled row's stamp is taken
inside the transaction that writes it, after that transaction's first statement (`settle` claims
the hold first, a fold locks the team first), so it is never earlier than the transaction's start.
The run takes one instant from the database's clock and uses it for both halves of the proof: a day
is closed once it ended `SKEW` (an allowance for an app host's clock against the database's) before
that instant, so a transaction that begins after the instant stamps at or after the closed days'
end; and the run waits, up to `WAIT_S`, until every client transaction that began before the
instant has ended (`pg_stat_activity`), rolling nothing while one is still open. The cron host's own
clock decides nothing. A session the run's role cannot see (no `pg_read_all_stats`) cannot be
proved closed, so it counts as open. The day is then read in `CHUNK` slices, each its own short
read, and written in one transaction that also moves the cursor, so a cap read sees a day either
wholly here or wholly in `TagSpend`. The first run starts at the first day of the current month.

The safety net: once a UTC day, the last `RECHECK_DAYS` rolled days are summed again and replaced
where they differ, with a warning. A difference means a row was stamped into a day that had ended,
which the stamping rule above forbids.

Holds no session across the slices, and commits once per day written.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from ..domain.money import tag_rollup
from ..infra.db import session_maker
from ..timeutil import utcnow_naive

SKEW = timedelta(minutes=10)
WAIT_S = 30.0
CHUNK = timedelta(hours=1)
RECHECK_DAYS = 2
log = logging.getLogger("treg.ledger")
# Transactions of other client sessions of this database that began before :t0. PostgreSQL shows a
# session of another role to a role without pg_read_all_stats with every column but its ids NULL,
# backend_type included: such a session counts, since nothing shows its transaction has ended. So does
# one with `track_activities` off, whose transaction start is NULL while it is open.
_OPEN_BEFORE = text(
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND pid <> pg_backend_pid() AND (backend_type IS NULL OR "
    "(backend_type = 'client backend' AND (xact_start < :t0 OR state = 'disabled')))")


async def database_now(session_factory) -> datetime:
    """The database's clock, naive UTC: the one instant a run decides with."""
    async with session_factory() as db:
        if db.get_bind().dialect.name == "postgresql":
            at = (await db.execute(text("SELECT statement_timestamp() AT TIME ZONE 'UTC'"))).scalar_one()
        else:
            at = datetime.fromisoformat(str((await db.execute(text("SELECT CURRENT_TIMESTAMP"))).scalar_one()))
        await db.commit()
    return at


async def open_writers(session_factory, t0: datetime, *, wait_s: float = WAIT_S) -> int:
    """0 once every client transaction that began before `t0` (database time, naive UTC) has ended,
    else how many still are after `wait_s`. Always 0 on SQLite, which has one writer at a time and
    no activity view."""
    async with session_factory() as db:
        if db.get_bind().dialect.name != "postgresql":
            return 0
        t0 = t0.replace(tzinfo=timezone.utc)
        deadline = time.monotonic() + wait_s
        while True:
            still = int((await db.execute(_OPEN_BEFORE, {"t0": t0})).scalar_one())
            await db.commit()
            if still == 0 or time.monotonic() >= deadline:
                return still
            await asyncio.sleep(0.5)


def _month_start(at: datetime) -> str:
    return tag_rollup.day_str(at.replace(day=1))


async def _sum_day(session_factory, day: str) -> dict[tag_rollup.Key, tuple[int, int]]:
    start = tag_rollup.day_start(day)
    end = start + timedelta(days=1)
    sums: dict[tag_rollup.Key, tuple[int, int]] = {}
    at = start
    while at < end:
        async with session_factory() as db:
            part = await tag_rollup.settled_sums(db, at, min(at + CHUNK, end))
        for key, (amount, n) in part.items():
            was = sums.get(key, (0, 0))
            sums[key] = (was[0] + amount, was[1] + n)
        at += CHUNK
    return sums


async def refresh(session_factory=session_maker, *, now: datetime | None = None,
                  max_days: int = 40, wait_s: float = WAIT_S) -> dict:
    """Roll up to `max_days` closed days, then the daily recheck once caught up. Returns
    `{rolled: [days], rows, next_day, caught_up, waiting, rechecked: [differences]}`, where
    `waiting` counts the transactions still open that kept this run from rolling anything. `now`
    stands in for the database's clock in tests; the open-transaction wait always reads the real one."""
    t0 = await database_now(session_factory)
    at = now or t0
    closed_before = tag_rollup.day_str(at - SKEW)  # days before this one ended SKEW ago
    first = _month_start(at - SKEW)
    rolled: list[str] = []
    rows = 0
    async with session_factory() as db:
        state = await tag_rollup.cursor(db, first_day=first)
        day = state.next_day
        await db.commit()
    waiting = await open_writers(session_factory, t0, wait_s=wait_s) if day < closed_before else 0
    if waiting:
        log.warning("tagspend rollup waits: %s transactions older than the run are still open; "
                    "nothing rolled", waiting)
        return {"rolled": [], "rows": 0, "next_day": day, "caught_up": False,
                "waiting": waiting, "rechecked": []}
    while day < closed_before and len(rolled) < max_days:
        sums = await _sum_day(session_factory, day)
        async with session_factory() as db:
            state = await tag_rollup.cursor(db, first_day=first, lock=True)
            if state.next_day != day:   # another run wrote it; carry on from where that one is
                day = state.next_day
                await db.rollback()
                continue
            await tag_rollup.replace_day(db, day, sums)
            state.next_day = tag_rollup.next_day(day)
            state.updated_at = utcnow_naive()
            db.add(state)
            await db.commit()
        rolled.append(day)
        rows += len(sums)
        day = tag_rollup.next_day(day)
    caught_up = day >= closed_before
    rechecked = await _recheck(session_factory, at, first) if caught_up else []
    return {"rolled": rolled, "rows": rows, "next_day": day, "caught_up": caught_up,
            "waiting": 0, "rechecked": rechecked}


async def _recheck(session_factory, at: datetime, first: str) -> list[dict]:
    today = tag_rollup.day_str(at)
    async with session_factory() as db:
        state = await tag_rollup.cursor(db, first_day=first)
        if state.rechecked_on == today:
            await db.rollback()
            return []
        days, day = [], state.next_day
        for _ in range(RECHECK_DAYS):
            day = tag_rollup.day_str(tag_rollup.day_start(day) - timedelta(days=1))
            if day < state.first_day:
                break
            days.append(day)
        await db.rollback()
    differed: list[dict] = []
    for day in days:
        sums = await _sum_day(session_factory, day)
        async with session_factory() as db:
            state = await tag_rollup.cursor(db, first_day=first, lock=True)
            if not (state.first_day <= day < state.next_day):
                await db.rollback()
                continue
            live = await tag_rollup.live_orgs(db, {key[0] for key in sums})
            sums = {key: value for key, value in sums.items() if key[0] in live}
            held = await tag_rollup.day_rows(db, day)
            changed = {key for key in sums.keys() | held.keys() if sums.get(key) != held.get(key)}
            if changed:
                for key in sorted(changed):
                    differed.append({"day": day, "org_id": key[0], "dim": key[1],
                                     "rolled": held.get(key, (0, 0)), "recounted": sums.get(key, (0, 0))})
                log.warning("tagspend rollup recheck differs: day=%s keys=%s", day, len(changed))
                await tag_rollup.replace_day(db, day, sums)
            await db.commit()
    async with session_factory() as db:
        state = await tag_rollup.cursor(db, first_day=first, lock=True)
        state.rechecked_on = today
        state.updated_at = utcnow_naive()
        db.add(state)
        await db.commit()
    return differed
