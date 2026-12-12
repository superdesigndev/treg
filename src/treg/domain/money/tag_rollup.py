"""`TagSpendDay`: closed UTC days of settled `TagSpend`, summed per tag value.

The rows a cap read would otherwise re-sum on every call. Only settled rows are rolled up, and only
for days that have ended: a settled row carries the instant it settled, so nothing settled is
written into a past day, and an open hold's row stays in `TagSpend` until it settles or goes. The
cursor row says which days are rolled up; `tag_spent_since` reads those from here and every other
day, and every open hold, from `TagSpend` (docs/context/architecture/money.md, "Tag spend rollup").

This module is the only writer of `tagspendday` and `tagspendrollupcursor`. It never commits; the
worker that calls it (`application.tag_spend_rollup`) owns the sessions.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import case, delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import Org, TagSpend, TagSpendDay, TagSpendRollupCursor, _now

# What the id of a row collecting what an earlier allowance charge still owed carries
# (`allowance._owe`): its queued charge's, its settle entry's and its tag rows' `hold_id`.
OWED_INFIX = ":owed:"


def a_call(call_id) -> object:
    """1 for a row of a call, 0 for one collecting what a call owed: summed, a count of calls."""
    return func.coalesce(func.sum(case((call_id.contains(OWED_INFIX), 0), else_=1)), 0)

CURSOR_ID = "tagspend"
_WRITE_BATCH = 1_000

Key = tuple[int, str, str]  # (org_id, dim, val)


def day_str(at: datetime) -> str:
    return at.strftime("%Y-%m-%d")


def day_start(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d")


async def rolled_range(db: AsyncSession) -> tuple[datetime, datetime] | None:
    """`[first, next)` as midnights, the days `TagSpendDay` holds completely; None when it holds none."""
    row = (await db.execute(select(TagSpendRollupCursor.first_day, TagSpendRollupCursor.next_day)
                            .where(TagSpendRollupCursor.id == CURSOR_ID))).first()
    if row is None or row[0] >= row[1]:
        return None
    return day_start(row[0]), day_start(row[1])


async def cursor(db: AsyncSession, *, first_day: str, lock: bool = False) -> TagSpendRollupCursor:
    """The cursor row, created at `first_day` with nothing rolled up when there is none yet."""
    query = select(TagSpendRollupCursor).where(TagSpendRollupCursor.id == CURSOR_ID)
    if lock:
        query = query.with_for_update()
    state = (await db.execute(query)).scalars().first()
    if state is None:
        state = TagSpendRollupCursor(id=CURSOR_ID, first_day=first_day, next_day=first_day)
        db.add(state)
        await db.flush()
    return state


async def settled_sums(db: AsyncSession, start: datetime, end: datetime) -> dict[Key, tuple[int, int]]:
    """Settled `TagSpend` with `start <= created_at < end`, per tag value: `(amount, rows)`.
    Over the `created_at` index, so a caller bounds the window to keep one statement short."""
    rows = (await db.execute(
        select(TagSpend.org_id, TagSpend.dim, TagSpend.val,
               func.coalesce(func.sum(TagSpend.amount_micro), 0), a_call(TagSpend.hold_id))
        .where(TagSpend.settled.is_(True), TagSpend.created_at >= start, TagSpend.created_at < end)
        .group_by(TagSpend.org_id, TagSpend.dim, TagSpend.val))).all()
    return {(int(org), dim, val): (int(amount), int(n)) for org, dim, val, amount, n in rows}


async def live_orgs(db: AsyncSession, org_ids: set[int], *, lock: bool = False) -> set[int]:
    """The teams of `org_ids` that still exist. With `lock`, each is held FOR KEY SHARE until this
    transaction ends: a team's deletion (its DELETE of the team row) waits for it, a balance
    update does not."""
    ordered = sorted(org_ids)
    live: set[int] = set()
    for i in range(0, len(ordered), _WRITE_BATCH):
        query = select(Org.id).where(Org.id.in_(ordered[i:i + _WRITE_BATCH])).order_by(Org.id)
        if lock:
            query = query.with_for_update(read=True, key_share=True)
        live |= set((await db.execute(query)).scalars().all())
    return live


async def replace_day(db: AsyncSession, day: str, sums: dict[Key, tuple[int, int]]) -> None:
    """Make `day`'s rows exactly `sums`, deleted teams left out.

    The rollup rows first, the team rows last: the order a team's deletion takes them in (its
    rollup rows in the walk, then the team row). A deletion that took a team's rows first makes
    the DELETE below wait until it commits; one that comes after the INSERT cannot see these rows
    and deletes them in its pass after the team row, or else the team row is still there and its
    DELETE waits on the lock taken here. A team already gone loses its rows before the commit."""
    await db.execute(delete(TagSpendDay).where(TagSpendDay.day == day))
    at = _now()
    rows = [{"org_id": org, "dim": dim, "val": val, "day": day, "amount_micro": amount,
             "calls": n, "updated_at": at}
            for (org, dim, val), (amount, n) in sorted(sums.items())]
    for i in range(0, len(rows), _WRITE_BATCH):
        await db.execute(TagSpendDay.__table__.insert(), rows[i:i + _WRITE_BATCH])
    orgs = {key[0] for key in sums}
    gone = sorted(orgs - await live_orgs(db, orgs, lock=True))
    for i in range(0, len(gone), _WRITE_BATCH):
        await db.execute(delete(TagSpendDay).where(
            TagSpendDay.day == day, TagSpendDay.org_id.in_(gone[i:i + _WRITE_BATCH])))


async def day_rows(db: AsyncSession, day: str) -> dict[Key, tuple[int, int]]:
    rows = (await db.execute(
        select(TagSpendDay.org_id, TagSpendDay.dim, TagSpendDay.val, TagSpendDay.amount_micro,
               TagSpendDay.calls).where(TagSpendDay.day == day))).all()
    return {(int(org), dim, val): (int(amount), int(n)) for org, dim, val, amount, n in rows}


def next_day(day: str) -> str:
    return day_str(day_start(day) + timedelta(days=1))
