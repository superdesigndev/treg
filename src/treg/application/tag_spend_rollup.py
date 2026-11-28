"""Roll closed UTC days of settled `TagSpend` into `TagSpendDay` (the `treg-worker tagspend rollup`
cron), so a monthly tag cap reads a row per day instead of every tag row of the month.

A day is rolled up once it ended at least `GRACE` ago: a settled row is stamped inside the money
transaction that writes it, and the grace is far longer than any such transaction, so by then every
row stamped in the day has committed. The day is read in `CHUNK` slices, each its own short read,
then written in one transaction that also moves the cursor, so a cap read sees a day either wholly
here or wholly in `TagSpend`. The first run starts at the first day of the current month.

The safety net: once a UTC day, the last `RECHECK_DAYS` rolled days are summed again and replaced
where they differ, with a warning. A difference means a settled row committed after its day was
rolled up; until the recheck, a cap read counted it low by that row.

Holds no session across the slices, and commits once per day written.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ..domain.money import tag_rollup
from ..infra.db import session_maker
from ..timeutil import utcnow_naive

GRACE = timedelta(hours=1)
CHUNK = timedelta(hours=1)
RECHECK_DAYS = 2
log = logging.getLogger("treg.ledger")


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
                  max_days: int = 40) -> dict:
    """Roll up to `max_days` closed days, then the daily recheck once caught up.
    Returns `{rolled: [days], rows, next_day, caught_up, rechecked: [differences]}`."""
    at = now or utcnow_naive()
    closed_before = tag_rollup.day_str(at - GRACE)  # days before this one have ended GRACE ago
    first = _month_start(at - GRACE)
    rolled: list[str] = []
    rows = 0
    async with session_factory() as db:
        state = await tag_rollup.cursor(db, first_day=first)
        day = state.next_day
        await db.commit()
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
            "rechecked": rechecked}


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
