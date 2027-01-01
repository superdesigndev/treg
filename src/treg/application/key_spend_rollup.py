"""Fold the ledger's `settle` entries into per-team, per-key, per-tool, per-day spend (`ApiKeySpendDay`).

Why this exists: "what did each API key spend" is a sum over every settle entry of the window plus
one audit lookup per charge to find the key. Run on every page open, that is the whole window of a
large team's ledger read into a web process next to the money path. Here the same entries are
consumed once, incrementally, by the `treg-worker spend rollup` cron, and the pages read a few
small rows per key and day.

Attribution (`docs/context/architecture/money.md`, "Spend per API key"): the money is only ever
the ledger's. The audit row supplies the key: `CallRecord.call_ref` is the ledger `call_id` of a
metered call. A routed child (`<ref>:r1`) or an overflow hold (`<ref>:overflow`) settles under a
suffixed id whose own audit row may not exist, so those fall back to the part before the first
colon. A charge with no keyed audit row of the same team (a dashboard or connector call, a hub run,
a call from before keys were recorded, or a row `audit.py` shed) goes to the team's one
"not attributed" line, `api_key_id = 0`. So per-key lines plus that line always equal the ledger.

How it walks the ledger: ledger ids are random, so the position is `(created_at, id)`, read in
that order over the `created_at` index. Entries younger than `LAG` wait for the next run: the
audit row that names the key is written after the settle, through a queue. The first run starts
at the first UTC day of `HISTORY_DAYS`; a capped run (`max_rows`) stops there, and the next run
resumes, so the first backfill catches up over several runs.

The safety net: once a UTC day, after the fold has passed midnight, the last `RECOUNT_DAYS`
complete days are checked per team against the ledger, and a team that needs it is recomputed from
the ledger, which REPLACES its folded rows. It is a lease on the cursor row, resumable team by team
and capped per run (see `recount`). That repairs a settle that committed after the fold had passed
its timestamp (the team's totals differ), and an audit row that arrived after the lag (the team has
charges on its "not attributed" line). A team with neither has nothing to repair: settle entries are
only ever added, so equal totals are the same entries. A recount that differs from the fold is
logged as a warning.

The key lookups (`call_ref IN (...)` over `callrecord`, a random read per ref) go to the read
session, the replica when one is configured. Each one first waits, at most `MAX_REPLAY_WAIT`,
for the replica to replay the primary's WAL up to its insert position after the batch's ledger
entries were read, so it sees every audit row the primary had then: the fold's view on the
primary. The position is read before the batch locks the cursor, because the lock writes WAL of
its own, which an idle primary may not flush while the batch holds it; under the lock the batch
checks no other run moved the cursor since it read the entries, and reads again if one did. A
replica still short of it stops the run before anything is folded (`replica_behind`), and the
next run retries. An idle primary moves no WAL, so a caught-up replica always passes. The recount
reads days that are over, so it waits once per run, for the position the primary had when the run
began it.

This module is the only writer of `apikeyspendday` and `apikeyspendcursor` (team deletion clears a
team's rows with the team). It reads `ledgerentry` and `callrecord`, never holds a session longer
than one batch, and commits once per batch.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from sqlalchemy import case, delete, func, literal_column, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..infra.db import read_session_maker, session_maker
from ..models import ApiKeySpendCursor, ApiKeySpendDay, CallRecord, LedgerEntry
from ..timeutil import utcnow_naive
from .call_record_partitions import whole_from

CURSOR_ID = "ledger"
NOT_ATTRIBUTED = 0
HISTORY_DAYS = 31          # the first backfill: today and the 30 days before it
LAG = timedelta(minutes=5)  # an audit row is queued; give it time to land before reading the key
BATCH_ROWS = 1_000
REF_BATCH = 500            # call refs per `call_ref IN (...)` lookup, over its index
RECOUNT_DAYS = 2
RECOUNT_SECONDS = 60.0                  # one run's time on the recount; the next run resumes
RECOUNT_PAGE = 200                      # teams whose folded totals are read at once
RECOUNT_CHECK_CHARGES = 200_000         # charges summed per ledger query of the check
RECOUNT_LEASE = timedelta(minutes=15)   # a run that dies holds the recount no longer than this
MAX_REPLAY_WAIT = 10.0                  # seconds a batch waits for the replica to replay to it
REPLAY_POLL = 0.5
log = logging.getLogger("treg.spend")
# Postgres matches the partial settle index only when the predicate is a constant in the
# statement; a bound `kind` lets a cached generic plan read every kind of a team's entries.
_SETTLE = literal_column("'settle'")

Bucket = tuple[int, str, int, str]   # (org_id, day, api_key_id, endpoint_id)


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


def _parent(ref: str) -> str:
    return ref.split(":", 1)[0]


class ReplicaBehind(Exception):
    """The read session has not replayed the primary's WAL to the batch within `MAX_REPLAY_WAIT`."""


async def _primary_lsn(db: AsyncSession) -> int | None:
    """The primary's WAL insert position, read on `db` after the batch's ledger entries and before
    it takes the cursor lock; None
    on SQLite or a database in recovery. The insert position, not the flushed one: audit rows commit
    with `synchronous_commit = off`, so the primary shows a row before its WAL is flushed. Read as
    a native `pg_lsn` (asyncpg's codec for it is an integer) and bound back the same way."""
    if db.get_bind().dialect.name != "postgresql":
        return None
    return (await db.execute(text(
        "SELECT CASE WHEN pg_is_in_recovery() THEN NULL ELSE pg_current_wal_insert_lsn() END"))).scalar()


async def _replayed(db: AsyncSession, lsn: int) -> bool:
    """Whether `db` holds everything up to the primary's `lsn`: true on a primary, and on a replica
    once its replay has passed `lsn` (false while it has replayed nothing)."""
    return bool((await db.execute(text(
        "SELECT NOT pg_is_in_recovery() OR COALESCE(pg_last_wal_replay_lsn() >= CAST(:lsn AS pg_lsn), false)"),
        {"lsn": lsn})).scalar())


async def _wait_replayed(db: AsyncSession, lsn: int | None) -> None:
    if lsn is None:
        return
    deadline = time.monotonic() + MAX_REPLAY_WAIT
    while not await _replayed(db, lsn):
        if time.monotonic() >= deadline:
            raise ReplicaBehind(lsn)
        await asyncio.sleep(REPLAY_POLL)


@asynccontextmanager
async def _reading(reader):
    """`reader` as a session: an open `AsyncSession` as it is, a session factory opened here."""
    if isinstance(reader, AsyncSession):
        yield reader
        return
    async with reader() as db:
        yield db


async def _keys_of(reader, refs: set[tuple[int, str]], primary_lsn: int | None) -> dict[tuple[int, str], int]:
    """`(org_id, call_ref) -> api_key_id` for exactly these refs and their parents, in small
    `call_ref IN (...)` lookups on the read session. Several audit rows can share a ref; the first
    one keys it. Raises `ReplicaBehind` before reading when that session has not replayed the
    primary to `primary_lsn` (None: no check, the reader is the primary)."""
    wanted = sorted({ref for _, ref in refs if ref} | {_parent(ref) for _, ref in refs if ref})
    found: dict[tuple[int, str], int] = {}
    if not wanted:
        return found
    async with _reading(reader) as db:
        await _wait_replayed(db, primary_lsn)
        for i in range(0, len(wanted), REF_BATCH):
            rows = (await db.execute(
                select(CallRecord.org_id, CallRecord.call_ref, CallRecord.api_key_id)
                .where(CallRecord.call_ref.in_(wanted[i:i + REF_BATCH]), CallRecord.api_key_id.is_not(None))
                .order_by(CallRecord.id))).all()
            for org_id, call_ref, key_id in rows:
                found.setdefault((int(org_id), call_ref), int(key_id))
    return found


async def _fold_into(reader, rows, buckets: dict[Bucket, list[int]], primary_lsn: int | None = None) -> None:
    """Add settle rows `(org_id, call_id, endpoint_id, amount_micro, created_at)` to `buckets`."""
    charged = [row for row in rows if row[3]]   # a zero settle moved no money and is no charge
    keys = await _keys_of(reader, {(int(org_id), call_id or "") for org_id, call_id, *_ in charged}, primary_lsn)
    for org_id, call_id, endpoint_id, amount, created_at in charged:
        ref = call_id or ""
        key_id = keys.get((org_id, ref), keys.get((org_id, _parent(ref)), NOT_ATTRIBUTED)) if ref else NOT_ATTRIBUTED
        bucket = buckets.setdefault((int(org_id), _day(created_at), key_id, endpoint_id or ""), [0, 0])
        bucket[0] += -int(amount)
        bucket[1] += 1


def _after(at: datetime, entry_id: str) -> list:
    """Entries after `(at, entry_id)` in `(created_at, id)` order. The bare `created_at >= at` is
    what makes the watermark an index bound: with the whole condition inside one OR, Postgres
    walks the `created_at` index from its first row on every batch. The OR then only orders the
    entries that share the watermark's instant."""
    return [LedgerEntry.created_at >= at,
            or_(LedgerEntry.created_at > at, LedgerEntry.id > entry_id)]


def _values(buckets: dict[Bucket, list[int]], at: datetime) -> list[dict]:
    return [dict(org_id=org_id, day=day, api_key_id=key_id, endpoint_id=endpoint_id,
                 spent_micro=spent, charges=charges, updated_at=at)
            for (org_id, day, key_id, endpoint_id), (spent, charges) in sorted(buckets.items())]


async def _attributable(db: AsyncSession, start: datetime) -> datetime:
    """`start`, or the first later day whose charges could all find their call: one counted without it is
    "not attributed" for good. A call can settle a day later, so `callrecord` must hold the day before
    whole too. Asked after the calls were looked up (`whole_from`)."""
    whole = await whole_from(db)
    return start if whole is None else max(start, whole + timedelta(days=1))


def _history_start(at: datetime) -> datetime:
    return _midnight(at) - timedelta(days=HISTORY_DAYS - 1)


async def _cursor(db: AsyncSession, at: datetime) -> ApiKeySpendCursor:
    """The cursor row, locked for this batch; created at the start of the history on first use."""
    state = (await db.execute(
        select(ApiKeySpendCursor).where(ApiKeySpendCursor.id == CURSOR_ID).with_for_update()
    )).scalar_one_or_none()
    if state is None:
        start = _history_start(at)
        state = ApiKeySpendCursor(id=CURSOR_ID, watermark_at=start, watermark_id="", history_from=_day(start))
        db.add(state)
    return state


async def _watermark(db: AsyncSession, at: datetime) -> tuple[datetime, str]:
    """Where the fold stands, read without the lock."""
    row = (await db.execute(select(ApiKeySpendCursor.watermark_at, ApiKeySpendCursor.watermark_id)
                            .where(ApiKeySpendCursor.id == CURSOR_ID))).first()
    return (row[0], row[1]) if row else (_history_start(at), "")


async def refresh(session_factory=session_maker, *, max_rows: int = 50_000,
                  batch_rows: int = BATCH_ROWS, now: datetime | None = None,
                  max_recount_seconds: float = RECOUNT_SECONDS,
                  read_session_factory=read_session_maker) -> dict:
    """One scheduled pass: fold up to `max_rows` new settle entries, then the daily recount once
    the fold has caught up. Returns `{rows, buckets, caught_up, watermark, recounted,
    replica_behind}`; a run stopped by a lagging replica folds nothing past its last batch.

    Each batch is its own short transaction: read the next settle entries after the watermark,
    then the primary's WAL position (so the replica must hold every audit row committed before
    the entries were read), then lock the cursor row and check the watermark has not moved (if
    another run moved it, read again); look the keys up, add them to their day rows, move the
    watermark, commit. The position is read before the lock because the lock writes WAL of its
    own, which an idle primary may not flush while the batch holds it. The lock serializes
    overlapping runs, and the addition happens in the database
    (`spent_micro = spent_micro + ...`), so nothing read in one batch is written back in another.
    """
    at = now or utcnow_naive()
    young = at - LAG
    consumed = 0
    touched: set[Bucket] = set()
    caught_up = False
    watermark = None
    insert_for = None
    behind = False
    while consumed < max_rows and not caught_up:
        async with session_factory() as db:
            insert_for = insert_for or _insert(db)
            start = await _watermark(db, at)
            limit = min(batch_rows, max_rows - consumed)
            rows = (await db.execute(
                select(LedgerEntry.org_id, LedgerEntry.call_id, LedgerEntry.endpoint_id,
                       LedgerEntry.amount_micro, LedgerEntry.created_at, LedgerEntry.id)
                .where(LedgerEntry.kind == _SETTLE, LedgerEntry.created_at < young, *_after(*start))
                .order_by(LedgerEntry.created_at, LedgerEntry.id).limit(limit))).all()
            lsn = None if read_session_factory is session_factory else await _primary_lsn(db)
            state = await _cursor(db, at)
            if (state.watermark_at, state.watermark_id) != start:
                await db.rollback()
                continue
            buckets: dict[Bucket, list[int]] = {}
            try:
                # With no replica the reader is this batch's own pool: read on this session rather
                # than wait on a second connection a one-connection pool can never give.
                if read_session_factory is session_factory:
                    await _fold_into(db, [row[:5] for row in rows], buckets)
                else:
                    await _fold_into(read_session_factory, [row[:5] for row in rows], buckets, lsn)
            except ReplicaBehind as exc:
                log.warning("spend rollup stopped: the read replica has not replayed to %s", exc.args[0])
                behind = True
                break
            if state.caught_up_at is None:      # the first build: it begins where the keys are known
                state.history_from = _day(await _attributable(db, datetime.fromisoformat(state.history_from)))
                buckets = {key: spent for key, spent in buckets.items() if key[1] >= state.history_from}
            if buckets:
                stmt = insert_for(ApiKeySpendDay).values(_values(buckets, at))
                table = ApiKeySpendDay.__table__
                await db.execute(stmt.on_conflict_do_update(
                    index_elements=["org_id", "day", "api_key_id", "endpoint_id"],
                    set_={"spent_micro": table.c.spent_micro + stmt.excluded.spent_micro,
                          "charges": table.c.charges + stmt.excluded.charges,
                          "updated_at": stmt.excluded.updated_at}))
            touched |= set(buckets)
            consumed += len(rows)
            if rows:
                state.watermark_at, state.watermark_id = rows[-1][4], rows[-1][5]
            caught_up = len(rows) < limit
            if caught_up and state.caught_up_at is None:
                state.caught_up_at = at
            state.updated_at = at
            db.add(state)
            watermark = state.watermark_at
            await db.commit()
    recounted = await recount(session_factory, now=at, max_seconds=max_recount_seconds,
                              read_session_factory=read_session_factory) if caught_up else []
    return {"rows": consumed, "buckets": len(touched), "caught_up": caught_up,
            "watermark": watermark.isoformat() if watermark else None, "recounted": len(recounted),
            "replica_behind": behind}


async def recount(session_factory=session_maker, *, now: datetime | None = None,
                  batch_rows: int = BATCH_ROWS, max_seconds: float = RECOUNT_SECONDS,
                  read_session_factory=read_session_maker) -> list[dict]:
    """The daily safety net: check the last `RECOUNT_DAYS` complete UTC days of every team that
    spent in them against the ledger, and recompute the teams `_to_recount` names. Runs once per UTC
    day, after a fold that caught up past midnight. Returns the teams and days whose recount
    differed from the fold (each also logged).

    A recount can outlast one cron interval, so it is a lease on the cursor row, taken before any
    team is read: `recount_day` names the day being recounted, `recount_owner` the run holding it
    until `recount_lease_until`. A run that finds a live lease held by another run skips the
    recount. Teams go in id order, and each team's rows are replaced in one transaction that
    re-checks the lease under the row lock and records the team as done (`recount_after_org`), so
    a later run resumes after it and two runs never replace the same team's days. One run spends
    at most `max_seconds` on it (always at least one team recounted or one group of teams found
    right, so a recount always moves), then hands the lease back; a run that dies keeps it only
    until it expires.
    """
    at = now or utcnow_naive()
    today = _midnight(at)
    started = time.monotonic()

    def clock() -> datetime:   # `at`, moved on by the time this run has spent
        return at + timedelta(seconds=time.monotonic() - started)

    owner = uuid.uuid4().hex
    async with session_factory() as db:
        state = await _cursor(db, at)
        # Called after a fold that caught up, so every entry older than the lag is folded; once
        # that is past midnight, the fold never touches the days before it again.
        if state.caught_up_at is None or state.recounted_on == _day(today) or at - LAG < today:
            await db.rollback()
            return []
        if state.recount_day == _day(today) and state.recount_owner \
                and state.recount_lease_until and state.recount_lease_until > at:
            await db.rollback()
            return []            # another run is recounting today
        if state.recount_day != _day(today):
            state.recount_day, state.recount_after_org = _day(today), 0
        state.recount_owner, state.recount_lease_until = owner, clock() + RECOUNT_LEASE
        state.updated_at = at
        after_org = state.recount_after_org
        first = max(today - timedelta(days=RECOUNT_DAYS), datetime.fromisoformat(state.history_from))
        db.add(state)
        await db.commit()
    days = [_day(first + timedelta(days=i)) for i in range((today - first).days)]
    async with session_factory() as db:
        lsn = None if read_session_factory is session_factory else await _primary_lsn(db)
    differed: list[dict] = []
    finished = await _recount_from(
        after_org, session_factory, first, today, days, at, batch_rows, differed,
        out_of_time=lambda: time.monotonic() - started >= max_seconds,
        owner=owner, clock=clock, read_factory=read_session_factory, primary_lsn=lsn)
    async with session_factory() as db:
        state = await _cursor(db, at)
        if state.recount_owner == owner:
            if finished:
                state.recounted_on, state.recount_day = _day(today), None
            state.recount_owner, state.recount_lease_until = None, None
            state.updated_at = at
            db.add(state)
        await db.commit()
    return differed


async def _recount_from(after_org: int, session_factory, first: datetime, until: datetime, days: list[str],
                        at: datetime, batch_rows: int, differed: list[dict], *, out_of_time, owner: str,
                        clock, read_factory, primary_lsn: int | None) -> bool:
    """Check every team after `after_org` and recount those that need it, adding what differed to
    `differed`. True once no team is left; False when the run has to stop first: out of time, the
    replica behind, or the lease lost. The cursor then holds the last team done."""
    moved = False
    while True:
        async with session_factory() as db:
            page = await _folded_page(db, days, after_org)
        for group in _groups(page):
            if moved and out_of_time():
                return False
            async with session_factory() as db:
                pending = await _to_recount(db, group, first, until)
            for org_id in pending:
                if moved and out_of_time():
                    return False
                try:
                    result = await _recount_team(session_factory, org_id, first, until, days, at, batch_rows,
                                                 owner=owner, clock=clock, read_factory=read_factory,
                                                 primary_lsn=primary_lsn)
                except ReplicaBehind as exc:
                    log.warning("spend rollup recount paused: the read replica has not replayed to %s", exc.args[0])
                    return False
                if result is None:
                    return False
                differed += result
                moved = True
            after_org = group[-1][0]
            if pending[-1:] != [after_org] and not await _mark_checked(
                    session_factory, after_org, at, owner=owner, clock=clock):
                return False
            moved = True
        if len(page) < RECOUNT_PAGE:
            return True


Folded = tuple[int, int, int, int]   # (org_id, spent_micro, charges, charges not attributed)


async def _folded_page(db: AsyncSession, days: list[str], after_org: int) -> list[Folded]:
    """The next `RECOUNT_PAGE` teams that spent on `days`, with what the fold holds for them there.
    A team every one of whose charges the fold missed is not found here; that needs each of them to
    commit later than the lag. The days are one unbroken run, given as a range: Postgres then walks
    the primary key in team order and stops at the page, where an `IN` list reads the whole table."""
    if not days:
        return []
    unattributed = case((ApiKeySpendDay.api_key_id == NOT_ATTRIBUTED, ApiKeySpendDay.charges), else_=0)
    rows = (await db.execute(
        select(ApiKeySpendDay.org_id, func.sum(ApiKeySpendDay.spent_micro),
               func.sum(ApiKeySpendDay.charges), func.sum(unattributed))
        .where(ApiKeySpendDay.org_id > after_org, ApiKeySpendDay.day >= days[0], ApiKeySpendDay.day <= days[-1])
        .group_by(ApiKeySpendDay.org_id).order_by(ApiKeySpendDay.org_id).limit(RECOUNT_PAGE))).all()
    return [(int(org_id), int(spent), int(charges), int(loose)) for org_id, spent, charges, loose in rows]


def _groups(page: list[Folded]) -> list[list[Folded]]:
    """`page` in order, cut so one ledger query sums about `RECOUNT_CHECK_CHARGES` charges at most
    (a larger team is a group of its own)."""
    groups: list[list[Folded]] = []
    size = 0
    for team in page:
        if not groups or size + team[2] > RECOUNT_CHECK_CHARGES:
            groups.append([])
            size = 0
        groups[-1].append(team)
        size += team[2]
    return groups


async def _to_recount(db: AsyncSession, group: list[Folded], first: datetime, until: datetime) -> list[int]:
    """The teams of `group` a recount can change, in order: the ledger's totals for the days are not
    the folded ones, or some charges have no key yet, whose audit row may have come since. Needs no
    `callrecord`; the ledger side is a sum over the partial settle index. Postgres plans it with the
    actual teams and days each time: the generic plan it may otherwise settle on after a few groups
    reads every team's entries of those days over the `created_at` index."""
    checked = [team for team in group if not team[3]]
    totals: dict[int, tuple[int, int]] = {}
    if checked:
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
        rows = (await db.execute(
            select(LedgerEntry.org_id, func.sum(LedgerEntry.amount_micro), func.count())
            .where(LedgerEntry.org_id.in_([team[0] for team in checked]), LedgerEntry.kind == _SETTLE,
                   LedgerEntry.amount_micro != 0,      # a zero settle is no charge (`_fold_into`)
                   LedgerEntry.created_at >= first, LedgerEntry.created_at < until)
            .group_by(LedgerEntry.org_id))).all()
        totals = {int(org_id): (-int(amount), int(charges)) for org_id, amount, charges in rows}
    return [org_id for org_id, spent, charges, loose in group
            if loose or totals.get(org_id, (0, 0)) != (spent, charges)]


async def _mark_checked(session_factory, org_id: int, at: datetime, *, owner: str, clock) -> bool:
    """Record every team up to `org_id` as done and renew the lease; False if the lease was lost."""
    async with session_factory() as db:
        state = await _cursor(db, at)
        if state.recount_owner != owner:
            await db.rollback()
            return False
        state.recount_after_org, state.recount_lease_until = org_id, clock() + RECOUNT_LEASE
        db.add(state)
        await db.commit()
    return True


async def _recount_team(session_factory, org_id: int, first: datetime, until: datetime,
                        days: list[str], at: datetime, batch_rows: int, *, owner: str,
                        clock, read_factory, primary_lsn: int | None) -> list[dict] | None:
    """One team's recount: read its settle entries over `(org_id, created_at)` in batches, each in
    its own session, then replace its rows for `days` in one short transaction that holds the
    cursor row, checks this run still owns the lease, and marks the team done. None if the lease
    was lost: nothing is written. `primary_lsn` is the run's, not the batch's: a replica that has
    replayed to it once passes every later check at once."""
    buckets: dict[Bucket, list[int]] = {}
    after: tuple[datetime, str] = (first, "")
    while True:
        async with session_factory() as db:
            rows = (await db.execute(
                select(LedgerEntry.org_id, LedgerEntry.call_id, LedgerEntry.endpoint_id,
                       LedgerEntry.amount_micro, LedgerEntry.created_at, LedgerEntry.id)
                .where(LedgerEntry.org_id == org_id, LedgerEntry.kind == _SETTLE,
                       LedgerEntry.created_at < until, *_after(*after))
                .order_by(LedgerEntry.created_at, LedgerEntry.id).limit(batch_rows))).all()
        await _fold_into(read_factory, [row[:5] for row in rows], buckets, primary_lsn)
        if len(rows) < batch_rows:
            break
        after = (rows[-1][4], rows[-1][5])
    differed = []
    async with session_factory() as db:
        state = await _cursor(db, at)
        if state.recount_owner != owner:
            await db.rollback()
            return None
        # Of a day before, the fold's rows are the better ones: they were counted with the calls there.
        kept_before = _day(await _attributable(db, first))
        days = [day for day in days if day >= kept_before]
        buckets = {key: spent for key, spent in buckets.items() if key[1] >= kept_before}
        folded = (await db.execute(
            select(ApiKeySpendDay.day, func.sum(ApiKeySpendDay.spent_micro), func.sum(ApiKeySpendDay.charges))
            .where(ApiKeySpendDay.org_id == org_id, ApiKeySpendDay.day.in_(days))
            .group_by(ApiKeySpendDay.day))).all()
        before = {day: (int(spent or 0), int(charges or 0)) for day, spent, charges in folded}
        for day in days:
            now_spent = sum(v[0] for k, v in buckets.items() if k[1] == day)
            now_charges = sum(v[1] for k, v in buckets.items() if k[1] == day)
            if before.get(day, (0, 0)) != (now_spent, now_charges):
                was = before.get(day, (0, 0))
                differed.append({"org_id": org_id, "day": day, "folded_micro": was[0], "recounted_micro": now_spent,
                                 "folded_charges": was[1], "recounted_charges": now_charges})
                log.warning("spend rollup recount differs: org=%s day=%s folded=%s/%s recounted=%s/%s",
                            org_id, day, was[0], was[1], now_spent, now_charges)
        # Key attribution can move without the day's total moving, so the rows are always replaced.
        await db.execute(delete(ApiKeySpendDay).where(
            ApiKeySpendDay.org_id == org_id, ApiKeySpendDay.day.in_(days)))
        if buckets:
            await db.execute(_insert(db)(ApiKeySpendDay).values(_values(buckets, at)))
        state.recount_after_org, state.recount_lease_until = org_id, clock() + RECOUNT_LEASE
        db.add(state)
        await db.commit()
    return differed
