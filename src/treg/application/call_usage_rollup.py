"""Fold `callrecord` into per-team, per-member, per-kind, per-tool, per-client daily counts (`CallUsageDay`).

Why this exists: the Usage page's counts and the observed-agents roster grouped a team's whole
30-day window of the audit table on every page open. The index finds the window, but every row is
a heap fetch of a wide audit row, so a busy team's report outlasted the report session's statement
timeout. Here the same rows are consumed once, incrementally, by the `treg-worker usage rollup`
cron, and the reports read a few rows per member and day plus the rows after the cursor
(`application/call_usage.py`).

How it walks the table: by primary key from a persisted cursor, exactly as `catalog_stats` does,
and for the same reasons. Rows younger than `LAG` wait for the next run, and everything from the
first young row onward is deferred, so a row still uncommitted when a run passes its id is never
skipped. Audit is lossy by design, so the one remaining race (a row queued for longer than the lag
before its insert) only undercounts by a row it already might have lost; there is no recount. The
first run starts at the first row of `HISTORY_DAYS`, found by bisection on the primary key.

Each batch is its own short transaction: lock the cursor row, read the next rows by id, add them
to their day rows in the database (`calls = calls + ...`), move the cursor, commit. The cursor and
the counts move together, which is what lets a reader add the rows after `cursor_id` without
counting any row twice. The lock is a no-op UPDATE, as in `identity.lock_user`: SQLite ignores
SELECT FOR UPDATE, and two overlapping runs there would fold the same rows twice.

A new cursor starts a new history: the rows of the days it counts are deleted in the same
transaction. Rows of days before it stay: `callrecord` may no longer have what they say, that a
member was active then, and no report counts a day before `history_from`. So deleting the cursor (the fallback to the live aggregate) and running the cron
again rebuilds the rollup instead of adding a second copy of it.

This module is the only writer of `callusageday` and `callusagecursor` (team deletion clears a
team's rows with the team).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import case, column, delete, func, select, table, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.governance.teams import call_record_copies
from ..domain.money.tag_rollup import live_orgs
from ..infra import team_guard
from ..infra.db import read_session_maker, session_maker
from ..models import CallRecord, CallUsageCursor, CallUsageDay, Membership, Org, User
from ..timeutil import utcnow_naive
from .call_record_partitions import LEGACY, TABLE, reads_a_replica, whole_from
from .catalog_stats import _first_id_at

CURSOR_ID = "callrecord"
HISTORY_DAYS = 31          # the first backfill: today and the 30 days before it
LAG = timedelta(seconds=60)  # same allowance `catalog_stats` gives audit commits
BATCH_ROWS = 5_000
LAST_SEEN_PAGE = 500       # members or teams whose last activity one statement of `keep_last_seen` looks up
LAST_SEEN_TIMEOUT = "30s"  # for each of its statements: a plan that scans a large team ends here
UPSERT_ROWS = 500          # day rows per INSERT, well inside both drivers' bind-parameter limits

Bucket = tuple[int, str, str, str, str, str]   # (org_id, day, user_email, kind, tool_name, client)


def _insert(db: AsyncSession):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


def _midnight(at: datetime) -> datetime:
    return at.replace(hour=0, minute=0, second=0, microsecond=0)


def _day(at: datetime) -> str:
    return at.strftime("%Y-%m-%d")


async def _upsert(db: AsyncSession, buckets: dict[Bucket, list], at: datetime) -> None:
    insert = _insert(db)
    later = func.greatest if db.get_bind().dialect.name == "postgresql" else func.max
    table = CallUsageDay.__table__
    values = [dict(org_id=org_id, day=day, user_email=email, kind=kind, tool_name=tool, client=client,
                   calls=calls, last_at=last_at, updated_at=at)
              for (org_id, day, email, kind, tool, client), (calls, last_at) in sorted(buckets.items())]
    for i in range(0, len(values), UPSERT_ROWS):
        stmt = insert(CallUsageDay).values(values[i:i + UPSERT_ROWS])
        await db.execute(stmt.on_conflict_do_update(
            index_elements=["org_id", "day", "user_email", "kind", "tool_name", "client"],
            set_={"calls": table.c.calls + stmt.excluded.calls,
                  "last_at": later(table.c.last_at, stmt.excluded.last_at),
                  "updated_at": stmt.excluded.updated_at}))


async def _lock_cursor(db: AsyncSession) -> CallUsageCursor | None:
    return (await db.execute(
        update(CallUsageCursor).where(CallUsageCursor.id == CURSOR_ID)
        .values(id=CallUsageCursor.id).returning(CallUsageCursor)
        .execution_options(synchronize_session=False))).scalar_one_or_none()


async def _hold_teams(db: AsyncSession, orgs: set[int]) -> set[int] | None:
    """The teams of `orgs` that exist, none of which can be deleted until this transaction ends; None when
    one is being deleted right now. The deletion takes this guard before its walk, so it neither misses a day
    row written here nor waits for one while this transaction waits for it."""
    if await team_guard.try_share(db, orgs, guard=team_guard.AUDIT_GUARD) != orgs:
        return None
    return await live_orgs(db, orgs)


async def refresh(session_factory=session_maker, *, max_rows: int = 500_000,
                  batch_rows: int = BATCH_ROWS, now: datetime | None = None) -> dict:
    """One scheduled pass: fold up to `max_rows` new audit rows. Returns
    `{rows, buckets, caught_up, cursor}`."""
    at = now or utcnow_naive()
    young = at - LAG
    consumed = 0
    touched: set[Bucket] = set()
    caught_up = False
    cursor_id = 0
    while consumed < max_rows and not caught_up:
        async with session_factory() as db:
            state = await _lock_cursor(db)
            new_history = state is None
            if state is None:
                start = _midnight(at) - timedelta(days=HISTORY_DAYS - 1)
                state = CallUsageCursor(id=CURSOR_ID, cursor_id=await _first_id_at(db, start) - 1,
                                        history_from=_day(start))
                db.add(state)
            since = datetime.fromisoformat(state.history_from)
            limit = min(batch_rows, max_rows - consumed)
            rows = (await db.execute(
                select(CallRecord.id, CallRecord.org_id, CallRecord.created_at, CallRecord.user_email,
                       CallRecord.kind, CallRecord.tool_name, CallRecord.client)
                .where(CallRecord.id > state.cursor_id).order_by(CallRecord.id).limit(limit))).all()
            if state.caught_up_at is None:      # the first build: days it can no longer read are not in it
                since = max(since, await whole_from(db) or since)
                state.history_from = _day(since)
            if new_history:
                await db.execute(delete(CallUsageDay).where(CallUsageDay.day >= state.history_from))
            buckets: dict[Bucket, list] = {}
            last: tuple[int, datetime] | None = None
            deferred, before = False, consumed
            cursor_id = state.cursor_id
            for row_id, org_id, created_at, email, kind, tool, client in rows:
                if created_at >= young:
                    deferred = True     # still inside the commit lag: this row and everything after it wait
                    break
                last = (int(row_id), created_at)
                consumed += 1
                if org_id is None or created_at < since:
                    continue            # no team to count it for, or before the history (the bisect edge)
                bucket = buckets.setdefault(
                    (int(org_id), _day(created_at), email, kind, tool, client or ""), [0, created_at])
                bucket[0] += 1
                bucket[1] = max(bucket[1], created_at)
            live = await _hold_teams(db, {bucket[0] for bucket in buckets})
            if live is None:
                consumed = before   # nothing of this batch is stored: the next run folds it
                break
            buckets = {bucket: count for bucket, count in buckets.items() if bucket[0] in live}
            if buckets:
                await _upsert(db, buckets, at)
            touched |= set(buckets)
            if last is not None:
                state.cursor_id, state.watermark = last
            caught_up = deferred or len(rows) < limit
            if caught_up and state.caught_up_at is None:
                state.caught_up_at = at
            state.updated_at = at
            db.add(state)
            cursor_id = state.cursor_id
            await db.commit()
    return {"rows": consumed, "buckets": len(touched), "caught_up": caught_up, "cursor": cursor_id}


async def keep_last_seen(read_factory=read_session_maker, session_factory=session_maker, *,
                         on_primary: bool = False, page: int = LAST_SEEN_PAGE) -> dict:
    """Keep the last activity of each member and each team idle since before the history began, as a
    day row from before it: once `callrecord` lets the old rows go, "was this agent or team ever
    active" and "when last" are answered from it. No report counts a day before `history_from`; such
    a row's `calls` is 1 whatever that day held.

    Reads the table that `callrecord` replaced while there is one, one index lookup per member or
    team, on the replica; without one it refuses unless `on_primary`. What it reads is older than
    `history_from`, so a replica's lag hides none of it, and activity since then that the replica
    does not show yet only adds a row nobody counts. Each team's row is written in a short transaction
    of its own, after the reading. A repeated run adds what is missing, also for the teams `skipped`
    because a deletion was under way. Returns `{members, teams, kept, skipped}`."""
    if not on_primary and not await reads_a_replica():
        raise RuntimeError("no read replica is configured, so this would read the primary database: "
                           "pass --on-primary if its call records are few")
    async with session_factory() as db:
        state = await db.get(CallUsageCursor, CURSOR_ID)
    if state is None or state.caught_up_at is None:
        raise RuntimeError("the usage rollup has not caught up yet: run `treg-worker usage rollup` first")
    begins = datetime.fromisoformat(state.history_from)
    out = {"members": 0, "teams": 0, "kept": 0, "skipped": 0}
    for of in ("members", "teams"):
        after = 0
        while True:
            async with read_factory() as db:
                looked_up, found = await _last_before(db, of, begins, after, page)
            if not looked_up:
                break
            after, out[of] = looked_up[-1], out[of] + len(looked_up)
            by_team: dict[tuple[int, datetime], list[dict]] = {}
            for call, team_made in found:
                by_team.setdefault((call.org_id, team_made), []).append(dict(
                    org_id=call.org_id, day=_day(call.created_at), user_email=call.user_email, kind=call.kind,
                    tool_name=call.tool_name, client=call.client or "", calls=1, last_at=call.created_at,
                    updated_at=utcnow_naive()))
            for (org_id, team_made), rows in by_team.items():
                kept = await _keep(session_factory, org_id, team_made, rows)
                out["kept"] += kept or 0
                out["skipped"] += kept is None
    return out


async def _last_before(db: AsyncSession, of: str, begins: datetime, after: int, page: int) -> tuple[list, list]:
    """The next members or teams after id `after`, and the last call before `begins` of each that has
    no activity since, with when its team was made."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text(f"SET LOCAL statement_timeout = '{LAST_SEEN_TIMEOUT}'"))
    calls = table(LEGACY if LEGACY in await call_record_copies(db) else TABLE,
                  *(column(c.name, c.type) for c in CallRecord.__table__.columns))
    last = select(calls.c.id).where(calls.c.created_at < begins).limit(1)
    if of == "members":
        subject = Membership
        active = select(CallUsageDay.day).where(CallUsageDay.org_id == Membership.org_id,
                                                CallUsageDay.user_email == User.email)
        # The address as a range, and in the order: only the index on (org_id, user_email, created_at)
        # then gives the first row without a sort. With `=` the planner may walk a large team's whole
        # history by time to find that a member has none.
        last = last.where(calls.c.org_id == Membership.org_id, calls.c.user_email >= User.email,
                          calls.c.user_email <= User.email).order_by(
            calls.c.user_email.desc(), calls.c.created_at.desc()).correlate(Membership, User)
    else:
        # Also a team whose active members have all left. Its last activity, whoever made it.
        subject = Org
        active = select(CallUsageDay.day).where(CallUsageDay.org_id == Org.id, CallUsageDay.user_email > "",
                                                CallUsageDay.day >= _day(begins))
        last = last.where(calls.c.org_id == Org.id, calls.c.user_email > "").order_by(
            calls.c.created_at.desc()).correlate(Org)
    query = select(subject.id, case((active.exists(), None), else_=last.scalar_subquery()), Org.created_at)
    if of == "members":
        query = query.join(User, User.id == Membership.user_id).join(Org, Org.id == Membership.org_id)
    looked_up = (await db.execute(query.where(subject.id > after, subject.created_at < begins)
                                  .order_by(subject.id).limit(page))).tuples().all()
    team_made = {call_id: made for _, call_id, made in looked_up if call_id is not None}
    found = (await db.execute(
        select(calls.c.id, calls.c.org_id, calls.c.created_at, calls.c.user_email, calls.c.kind, calls.c.tool_name,
               calls.c.client).where(calls.c.id.in_(team_made)))).all() if team_made else []
    return [subject_id for subject_id, *_ in looked_up], [(call, team_made[call.id]) for call in found]


async def _keep(session_factory, org_id: int, team_made: datetime, rows: list[dict]) -> int | None:
    """Write one team's rows -> how many were missing; None when the team is being deleted. A deleted
    team's id can be another's by now (SQLite gives the last one again), so when it was made counts too.

    The guard makes a deletion that starts now wait for this commit and take the rows with it, and is
    not waited for. On SQLite the cursor's no-op UPDATE does that: it is the write lock."""
    async with session_factory() as db:
        await _lock_cursor(db)
        if not await team_guard.try_share(db, [org_id], guard=team_guard.AUDIT_GUARD):
            return None
        if (await db.execute(select(Org.id).where(Org.id == org_id, Org.created_at == team_made))).first() is None:
            return 0
        written = (await db.execute(_insert(db)(CallUsageDay).values(rows)
                                    .on_conflict_do_nothing().returning(CallUsageDay.org_id))).all()
        await db.commit()
    return len(written)
