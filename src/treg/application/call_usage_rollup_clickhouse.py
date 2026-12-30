"""`treg-worker usage rollup` with the calls read from ClickHouse (`usage_rollup_source`), from the table
old calls are read from (`old_calls.py`).

The same fold as `call_usage_rollup`: the calls after the stored cursor are added to their day rows, and
the cursor moves in the same transaction. Only the reading differs: ClickHouse groups a range of ids,
so this database reads no audit row for it. The two sources therefore share one cursor, and either goes
on from where the other stopped.

The reports are right whatever ClickHouse does: they add the rows of this database after the cursor
themselves (`call_usage.py`). A copy that is behind, or down, only makes that tail longer. So this needs
`callrecord` to keep the last days, and a copy made in the order of the ids.

The first build stays with `call_usage_rollup`.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from . import call_usage_rollup as rollup
from ..config import get_settings
from ..infra import clickhouse
from ..infra.db import session_maker
from ..models import CallRecord, CallUsageCursor
from ..timeutil import utcnow_naive

STEP = 100_000               # ids that one query groups and one transaction adds
STALE = timedelta(hours=1)   # calls that wait longer than this mean that the copy stands still

_NEWEST = "SELECT max(id), max(created_at) FROM callrecord WHERE id > {after:Int64}"
_SETTLED = """SELECT max(id) FROM callrecord WHERE id > {after:Int64} AND id < (
    SELECT min(id) FROM callrecord WHERE id > {after:Int64} AND created_at >= {young:DateTime64(6, 'UTC')})"""
# A call without a team has 0 there.
_CALLS = """SELECT org_id, toString(toDate(created_at)) AS day, user_email, kind, tool_name, client, count(), max(created_at)
FROM callrecord FINAL
WHERE id > {after:Int64} AND id <= {upto:Int64} AND created_at >= {since:DateTime64(6, 'UTC')} AND org_id != 0
GROUP BY org_id, day, user_email, kind, tool_name, client"""


async def run(session_factory=session_maker, *, max_rows: int, now: datetime | None = None) -> dict:
    """One pass of `treg-worker usage rollup`, from the source the settings name."""
    if get_settings().usage_rollup_source == "postgres":
        return await rollup.refresh(session_factory=session_factory, max_rows=max_rows, now=now)
    return await refresh(session_factory, max_rows=max_rows, now=now)


async def _position(after: int) -> tuple[int, int]:
    """The highest id to add, and the copy's newest; `after` where there is none.

    The rule of `call_usage_rollup`, with the copy's newest call as the clock: the first call of the last
    `LAG` and every id after it wait, because a call beside them may still be on its way and nothing counts
    it later. The end is a call that the copy has, never an id it only passed over: those may be such calls."""
    [[newest, made]] = await clickhouse.job_query(_NEWEST, {"after": after})
    if not newest:
        return after, after
    young = datetime.fromisoformat(made) - rollup.LAG
    [[settled]] = await clickhouse.job_query(_SETTLED, {"after": after, "young": young})
    return max(int(settled), after), int(newest)


async def refresh(session_factory=session_maker, *, max_rows: int = 500_000, now: datetime | None = None) -> dict:
    """Add the calls after the cursor, up to about `max_rows` ids. No connection is held while
    ClickHouse is asked."""
    at = now or utcnow_naive()
    async with session_factory() as db:
        state = await db.get(CallUsageCursor, rollup.CURSOR_ID)
    if state is None or state.caught_up_at is None:
        return await rollup.refresh(session_factory=session_factory, max_rows=max_rows, now=now)
    cursor_id, since = state.cursor_id, datetime.fromisoformat(state.history_from)
    end, newest = await _position(cursor_id)
    calls, touched = 0, set()
    caught_up = end <= cursor_id + max_rows
    end = min(end, cursor_id + max_rows)
    while cursor_id < end:
        upto = min(cursor_id + STEP, end)
        rows = await clickhouse.job_query(_CALLS, {"after": cursor_id, "upto": upto, "since": since})
        buckets = {(int(org_id), day, email, kind, tool, client): [int(n), datetime.fromisoformat(last)]
                   for org_id, day, email, kind, tool, client, n, last in rows}
        async with session_factory() as db:
            state = await rollup._lock_cursor(db)
            if state is None or state.cursor_id != cursor_id:
                caught_up = False   # another run added these, or a new history began: the next run looks again
                break
            # The copy keeps a deleted team's calls until it learns of the deletion.
            live = await rollup._hold_teams(db, {bucket[0] for bucket in buckets})
            if live is None:
                caught_up = False   # a team is being deleted: the next run adds this range
                break
            buckets = {bucket: count for bucket, count in buckets.items() if bucket[0] in live}
            if buckets:
                await rollup._upsert(db, buckets, at)
                state.watermark = max(last for _, last in buckets.values())
            state.cursor_id, state.updated_at = upto, at
            db.add(state)
            await db.commit()
        cursor_id = upto
        calls += sum(n for n, _ in buckets.values())
        touched |= set(buckets)
    await _must_not_wait(session_factory, newest, at)
    return {"source": "clickhouse", "rows": calls, "buckets": len(touched), "caught_up": caught_up, "cursor": cursor_id}


async def _must_not_wait(session_factory, newest: int, at: datetime) -> None:
    """Fail when this database has a call after the copy's newest that the copy would long have had. What this
    run added stays."""
    async with session_factory() as db:
        made = (await db.execute(select(CallRecord.created_at).where(CallRecord.id > newest)
                                 .order_by(CallRecord.id).limit(1))).scalar()
    if made is not None and made < at - STALE:
        raise clickhouse.ClickHouseUnavailable("the copy is behind: calls wait for more than an hour")
