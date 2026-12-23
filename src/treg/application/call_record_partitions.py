"""The week partitions of a partitioned `callrecord`: create the coming ones, drop the expired
ones; and copy history from the plain `callrecord` into `callrecord_partitioned`, the partitioned
table alembic 0165 builds beside it (docs/context/architecture/data-model.md).

A row whose week has no partition cannot be inserted, so once `callrecord` is partitioned the
coming weeks must exist before they start: `maintain()` runs at every release
(`maintenance.RELEASE_TASKS`) and on the `treg-worker usage rollup` cron.

A partition is created as a plain table and attached, never with `CREATE TABLE ... PARTITION OF`:
attaching takes SHARE UPDATE EXCLUSIVE on `callrecord`, which audit inserts and readers do not
wait for, where `PARTITION OF` takes ACCESS EXCLUSIVE. For the same reason there is no default
partition: with one, every attach locks and scans it, and `DETACH ... CONCURRENTLY` is refused.

A partition holds one week, Monday to Monday, so what retention keeps past its limit is at most a
week of rows. Retention is `callrecord_retention_days` (0, the default, keeps everything): a week
whose last day is older than that is detached with `DETACH PARTITION ... CONCURRENTLY` and dropped, which returns its space to
the operating system at once and writes almost no WAL. A `DELETE` of the same rows would do neither.

Every function here is a no-op on a database where `callrecord` is not partitioned (SQLite, or a
PostgreSQL database built from the models). This module is the only writer of these partitions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from datetime import date, datetime, timedelta

from sqlalchemy import text

from ..config import get_settings
from ..domain.governance.teams import CALL_RECORD_COPY_LOCK_KEY
from ..infra.db import only_one_run, own_connection, session_maker
from ..timeutil import utcnow_naive
from .tag_spend_rollup import database_now, open_writers

TABLE = "callrecord"
STAGED = "callrecord_partitioned"   # the partitioned table alembic 0165 builds, filled by `backfill`
LEGACY = "callrecord_legacy"        # the name the plain table takes once the partitioned one replaces it
WEEKS_AHEAD = 4
LOCK_TIMEOUT = "3s"
DETACH_TIMEOUT = "60s"
# Ids are handed out before their rows commit, so a run copies only up to an id below which no row
# can still commit: it reads the highest id, then waits at most this long for every transaction
# that began before that moment to end.
WRITERS_WAIT_SECONDS = 300.0
# The staged table's comment (JSON) is what a run and the swap (alembic 0168) continue from.
# When the first run started: rows copied then can still get a late value.
NOTE_BACKFILL_STARTED = "backfill_started_at"
# Every row up to this id, down to the lowest copied one, is copied, and none can still commit there.
# The highest copied id says neither: an upgrade that stopped may have copied past an open writer.
NOTE_COPIED_UPTO = "copied_upto"
# Late `hit`/`verdict`/`cost_charged_micro` values: how far the backfill's resync got, when that pass began, and the
# cursor of a pass that has not finished. The swap reads them.
NOTE_RESYNCED_UPTO = "resynced_upto"
NOTE_RESYNCED_AT = "resynced_at"
NOTE_RESYNC_PASS = "resync_pass"
# A verdict lands at most a day after its row (an async task's answer is kept 24 h); the resync
# looks back a little further.
RESYNC_LOOK_BACK = timedelta(hours=25)
# The copy runs on the primary beside live traffic and its WAL is replayed by every replica, so by
# default it leaves the database idle about as long as each batch keeps it busy.
BACKFILL_BATCH_ROWS = 5_000
BACKFILL_PAUSE_SECONDS = 0.5
REPLICA_LAG_POLL_SECONDS = 5.0
# One backfill at a time (pg_try_advisory_lock); a constant no other advisory lock uses.
BACKFILL_LOCK_KEY = 0x63726266
DELETED_TEAM_BATCH = 10_000
# An erasure of call data rewrites rows of any age in `callrecord` and in its copies
# (`evidence_retention.erase_for_calls`). It and every copy batch take this transaction lock, so a
# batch either commits before the erasure reads the copies or reads its rows after the erasure
# committed. A constant no other advisory lock uses.
ERASURE_LOCK_KEY = 0x63726572
# How long a batch leaves its locks free after a team deletion kept it from starting.
COPY_LOCK_RETRY_SECONDS = 0.2
_NAME = re.compile(rf"^{TABLE}_w(\d{{4}})(\d{{2}})(\d{{2}})$")
_ADVISORY_KEY = 0x63726563  # one creator at a time; any constant no other advisory lock uses

log = logging.getLogger("treg.call_record_partitions")


def _week(day: date, offset: int = 0) -> date:
    """The Monday of `day`'s week, `offset` weeks later."""
    return day - timedelta(days=day.weekday()) + timedelta(weeks=offset)


def _name(week: date) -> str:
    return f"{TABLE}_w{week:%Y%m%d}"


async def _relkind(db, table: str) -> str | None:
    if db.get_bind().dialect.name != "postgresql":
        return None
    return (await db.execute(text(
        "SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:name)"), {"name": table})).scalar()


async def _week_tables(db, parent: str = TABLE) -> dict[date, tuple[str, bool, bool]]:
    """week -> (table name, attached, detach left unfinished), for the tables this module named.
    A table that is not attached was detached by a run that stopped before dropping it."""
    rows = (await db.execute(text(
        "SELECT c.relname, i.inhrelid IS NOT NULL, coalesce(i.inhdetachpending, false) "
        "FROM pg_class c LEFT JOIN pg_inherits i "
        "ON i.inhrelid = c.oid AND i.inhparent = to_regclass(:name) "
        "WHERE c.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = to_regclass(:name)) "
        "AND c.relkind = 'r' AND c.relname LIKE :pattern"),
        {"name": parent, "pattern": f"{TABLE}\\_w%"})).all()
    found = {}
    for name, attached, pending in rows:
        if match := _NAME.match(name):
            found[date(int(match[1]), int(match[2]), int(match[3]))] = (name, bool(attached), bool(pending))
    return found


async def _attached(db, parent: str) -> set[date]:
    return {week for week, (_, attached, _) in (await _week_tables(db, parent)).items() if attached}


async def _attach(db, week: date, parent: str) -> None:
    name, end = _name(week), _week(week, 1)
    await db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ADVISORY_KEY})
    if week in await _attached(db, parent):
        return
    await db.execute(text(f"CREATE TABLE IF NOT EXISTS {name} (LIKE {parent} INCLUDING DEFAULTS)"))
    await db.execute(text(
        f"ALTER TABLE {parent} ATTACH PARTITION {name} FOR VALUES FROM ('{week}') TO ('{end}')"))


async def ensure(weeks: list[date] | None = None, *, parent: str = TABLE,
                 session_factory=session_maker) -> list[str]:
    """Create the missing partitions among `weeks` (any day of each; default: this week
    and the next `WEEKS_AHEAD`), each in its own transaction, and return their names."""
    created = []
    async with session_factory() as db:
        if await _relkind(db, parent) != "p":
            return created
        if weeks is None:
            today = utcnow_naive().date()
            weeks = [_week(today, offset) for offset in range(WEEKS_AHEAD + 1)]
        missing = sorted({_week(day) for day in weeks} - await _attached(db, parent))
        await db.commit()
        for week in missing:
            await _attach(db, week, parent)
            await db.commit()
            created.append(_name(week))
    return created


async def drop_expired(retention_days: int, *, session_factory=session_maker) -> list[str]:
    """Detach and drop every partition whose rows are all older than `retention_days` days, so
    the last `retention_days` days are always whole. A detach that was interrupted is finished first."""
    dropped = []
    if retention_days < 1:
        return dropped
    async with session_factory() as db:
        if await _relkind(db, TABLE) != "p":
            return dropped
        oldest_kept = utcnow_naive().date() - timedelta(days=retention_days)
        expired = sorted((week, *state) for week, state in (await _week_tables(db)).items()
                         if _week(week, 1) <= oldest_kept)
        await db.commit()
        if not expired:
            return dropped
        # DETACH ... CONCURRENTLY runs as two transactions of its own, so it cannot run in one.
        async with own_connection(session_factory.kw["bind"].url, lock_timeout=LOCK_TIMEOUT,
                                  statement_timeout=DETACH_TIMEOUT) as connection:
            for _, name, attached, pending in expired:
                if attached:
                    how = "FINALIZE" if pending else "CONCURRENTLY"
                    await connection.execute(text(f"ALTER TABLE {TABLE} DETACH PARTITION {name} {how}"))
                await connection.execute(text(f"DROP TABLE {name}"))
                dropped.append(name)
    return dropped


async def maintain(*, session_factory=session_maker) -> dict:
    """One pass: the coming partitions exist, and with retention on, the expired ones are gone."""
    created = await ensure(session_factory=session_factory)
    dropped = await drop_expired(get_settings().callrecord_retention_days,
                                 session_factory=session_factory)
    if created or dropped:
        log.info("callrecord partitions: created %s, dropped %s", created, dropped)
    return {"created": created, "dropped": dropped}


async def ensure_for_release() -> int:
    return len(await ensure())


async def copies(db) -> list[str]:
    """The tables that hold copies of `callrecord` rows now: what must change with a row of
    `callrecord` that is rewritten long after it was written. None on SQLite."""
    if db.get_bind().dialect.name != "postgresql":
        return []
    return [name for name in (STAGED, LEGACY) if await _relkind(db, name) is not None]


async def wait_for_copy_batches(db) -> None:
    """Hold `ERASURE_LOCK_KEY` to the end of `db`'s transaction: the copy batch in flight commits
    first, and none starts before this transaction ends. No-op on SQLite."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ERASURE_LOCK_KEY})


async def lock_copy_batch(db) -> bool:
    """Take a copy batch's two locks to the end of `db`'s transaction -> False when a team deletion
    holds the second: roll back, which frees the first, and try again. Never wait for the second
    while holding the first: a deletion of several teams holds it shared and can wait for an
    erasure, which waits for the first."""
    await wait_for_copy_batches(db)
    return bool((await db.execute(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                  {"key": CALL_RECORD_COPY_LOCK_KEY})).scalar())


async def _columns(db, table: str) -> str:
    names = (await db.execute(text(
        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:name) "
        "AND attnum > 0 AND NOT attisdropped ORDER BY attnum"), {"name": table})).scalars().all()
    return ", ".join(f'"{name}"' for name in names)


async def _copy_ids(db, source: str, target: str, first: int, below: int, session_factory) -> int:
    """Copy the rows with `first <= id < below`, after creating the partitions their weeks need.
    The column list is read again for every batch, so a column added meanwhile is copied too."""
    columns = await _columns(db, source)
    oldest, newest = (await db.execute(text(
        f"SELECT min(created_at), max(created_at) FROM {source} "
        "WHERE id >= :first AND id < CAST(:below AS bigint)"), {"first": first, "below": below})).one()
    await db.commit()
    if oldest is None:
        return 0
    first_week, last_week = _week(oldest.date()), _week(newest.date())
    await ensure([_week(first_week, offset) for offset in range((last_week - first_week).days // 7 + 1)],
                 parent=target, session_factory=session_factory)
    # In statements of their own, before the INSERT takes its snapshot: see ERASURE_LOCK_KEY.
    while not await lock_copy_batch(db):
        await db.rollback()
        await asyncio.sleep(COPY_LOCK_RETRY_SECONDS)
    result = await db.execute(text(
        f"INSERT INTO {target} ({columns}) SELECT {columns} FROM {source} "
        "WHERE id >= :first AND id < CAST(:below AS bigint) ON CONFLICT DO NOTHING"),
        {"first": first, "below": below})
    await db.commit()
    return int(result.rowcount or 0)


async def staged_note(db) -> dict:
    """The JSON note on the staged table (empty when there is none or it is not JSON)."""
    raw = (await db.execute(text("SELECT obj_description(to_regclass(:name), 'pg_class')"),
                            {"name": STAGED})).scalar()
    try:
        note = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return note if isinstance(note, dict) else {}


async def _write_note(db, note: dict) -> None:
    # COMMENT takes no bind parameters; the note is JSON this code wrote, quotes doubled.
    literal = json.dumps(note, sort_keys=True).replace("'", "''")
    await db.execute(text(f"COMMENT ON TABLE {STAGED} IS '{literal}'"))
    await db.commit()


async def replica_lag_seconds() -> float:
    """How far the read replica's replay is behind, in seconds; 0 without a replica (the read
    pool is then the primary, where `pg_last_xact_replay_timestamp()` is NULL)."""
    from ..infra.db import read_session_maker

    async with read_session_maker() as db:
        lag = (await db.execute(text(
            "SELECT EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp())"))).scalar()
    return max(float(lag or 0), 0.0)


async def reads_a_replica() -> bool:
    """Whether the read pool reaches a server in recovery (a replica). Without one it is the
    primary, whose replay lag always reads 0, so a lag brake would never wait."""
    from ..infra.db import read_session_maker

    async with read_session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            return False
        return bool((await db.execute(text("SELECT pg_is_in_recovery()"))).scalar())


def _delete_team_rows(table: str):
    # `org_id` on the outer side too: with no statistics yet the planner may join the few chosen
    # keys to a scan of every partition.
    return text(f"DELETE FROM {table} WHERE org_id = :org_id AND (id, created_at) IN "
                f"(SELECT id, created_at FROM {table} WHERE org_id = :org_id ORDER BY id LIMIT :batch)")


async def delete_rows_of_deleted_teams(*, table: str = STAGED, batch: int = DELETED_TEAM_BATCH,
                                       between_batches=None, session_factory=session_maker) -> int:
    """Delete from a partitioned `table` the rows of teams that no longer exist, `batch` rows per
    committed transaction -> rows deleted. A team deletion of this build removes the copies
    itself (`CALL_RECORD_COPY_LOCK_KEY`); this takes what any other delete left. Postgres cannot
    skip through an index, so the distinct teams are walked one `(org_id, id)` probe each, and each
    kept only `NOT EXISTS` in `org`; an anti-join against `org` would read every row. `between_batches` runs after every delete that
    took rows, of a small team too, and stops the sweep by returning False."""
    deleted = 0
    async with session_factory() as db:
        if await _relkind(db, table) != "p":
            return 0
        gone = (await db.execute(text(f"""
            WITH RECURSIVE team AS (
                SELECT min(org_id) AS org_id FROM {table}
                UNION ALL
                SELECT (SELECT min(org_id) FROM {table} WHERE org_id > team.org_id)
                FROM team WHERE team.org_id IS NOT NULL
            )
            SELECT team.org_id FROM team
            WHERE team.org_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM org WHERE org.id = team.org_id)
        """))).scalars().all()
        await db.commit()
        for org_id in gone:
            while True:
                result = await db.execute(_delete_team_rows(table), {"org_id": org_id, "batch": batch})
                await db.commit()
                rows = int(result.rowcount or 0)
                deleted += rows
                if rows and between_batches is not None and not await between_batches():
                    return deleted
                if rows < batch:
                    break
    return deleted


async def backfill(days: int, *, batch_rows: int = BACKFILL_BATCH_ROWS, max_seconds: float | None = None,
                   pause: float = BACKFILL_PAUSE_SECONDS, max_replica_lag: float | None = None,
                   session_factory=session_maker) -> dict:
    """Copy the last `days` days of call records from the plain `callrecord` into
    `callrecord_partitioned`, which nothing reads yet
    -> {phase, copied, batches, reached, done, waiting, deleted_orphans, replica_waits, resynced}, with
    `busy: True` and nothing done when another backfill holds the lock
    (`phase: "before_swap"`, or None when there is nothing to copy into).

    Rows keep their ids. Each batch is one transaction over a bounded id range, and no batch
    takes a lock a reader or a writer waits for. A run first copies what was written since the
    last one (above `NOTE_COPIED_UPTO`), then continues below the lowest id the target holds, newest
    first, until the rows are older than `days`. A run that stops (`max_seconds`, a failure) is resumed by running it
    again; `done` is true when the cutoff or the first row was reached. The highest id when the copy
    starts bounds the run, so no batch, the first included, takes rows written while it ran.
    Nothing is copied until every transaction older than the moment that id was read has ended
    (`WRITERS_WAIT_SECONDS`): one of them may still commit a lower id, which no later run would
    look for. `waiting` counts those still open when the wait ended; `done` is then false.

    Each run first deletes the copied rows of teams deleted since (`delete_rows_of_deleted_teams`),
    and last resyncs late `hit`/`verdict`/`cost_charged_micro` values (`_resync_late_verdicts`). With
    `max_replica_lag` (seconds), it waits between batches while the read replica is further behind
    than that; without a replica behind the read pool it refuses (`refused`) and copies nothing.
    """
    if days < 1 or batch_rows < 1:
        raise ValueError("days and batch_rows must be >= 1")
    started = time.monotonic()
    cutoff = utcnow_naive() - timedelta(days=days)
    run_started = utcnow_naive()
    out = {"phase": None, "copied": 0, "batches": 0, "reached": None, "done": True, "waiting": 0,
           "deleted_orphans": 0, "replica_waits": 0, "resynced": 0}

    def remaining() -> float:
        return math.inf if max_seconds is None else max_seconds - (time.monotonic() - started)

    def spent() -> bool:
        return remaining() <= 0

    if max_replica_lag is not None and not await reads_a_replica():
        return {**out, "done": False, "refused": "--max-replica-lag needs a read replica "
                "(TREG_READ_DATABASE_URL); the read pool reaches the primary, whose lag reads 0"}
    async with only_one_run(BACKFILL_LOCK_KEY) as alone:
        if not alone:
            return {**out, "done": False, "busy": True}
        return await _backfill(out, cutoff=cutoff, run_started=run_started, batch_rows=batch_rows,
                               pause=pause, max_replica_lag=max_replica_lag, spent=spent, remaining=remaining,
                               session_factory=session_factory)


async def _backfill(out: dict, *, cutoff, run_started, batch_rows: int, pause: float,
                    max_replica_lag: float | None, spent, remaining, session_factory) -> dict:
    async def between_batches() -> bool:
        """Pause, and wait for the replica -> False when the time budget is spent: stop there."""
        if spent():
            return False
        await asyncio.sleep(min(pause, remaining()))
        while (max_replica_lag is not None and not spent()
               and await replica_lag_seconds() > max_replica_lag):
            out["replica_waits"] += 1
            await asyncio.sleep(min(REPLICA_LAG_POLL_SECONDS, remaining()))
        return not spent()

    async with session_factory() as db:
        if await _relkind(db, TABLE) != "r" or await _relkind(db, STAGED) != "p":
            return out
        out["phase"] = "before_swap"
        # Another session could hold a cached range of ids and use a low one much later.
        cache = (await db.execute(text(
            "SELECT seqcache FROM pg_sequence WHERE seqrelid = "
            "to_regclass(pg_get_serial_sequence(:name, 'id'))"), {"name": TABLE})).scalar()
        if cache != 1:
            return {**out, "done": False,
                    "refused": f"the id sequence of {TABLE} has CACHE {cache}; the copy needs CACHE 1"}
        note = await staged_note(db)
        if NOTE_BACKFILL_STARTED not in note:
            note[NOTE_BACKFILL_STARTED] = utcnow_naive().isoformat()
        if NOTE_COPIED_UPTO not in note:
            # A run of a build without this note copied no id that was not confirmed.
            newest_copied = (await db.execute(text(f"SELECT max(id) FROM {STAGED}"))).scalar()
            if newest_copied is not None:
                note[NOTE_COPIED_UPTO] = int(newest_copied)
        await _write_note(db, note)
        out["deleted_orphans"] = await delete_rows_of_deleted_teams(
            between_batches=between_batches, session_factory=session_factory)
        if out["deleted_orphans"] and spent():
            return {**out, "done": False}
        # The run copies up to here; what is written meanwhile is the next run's.
        top = int((await db.execute(text(f"SELECT max(id) FROM {TABLE}"))).scalar() or 0)
        await db.commit()
        out["waiting"] = await open_writers(session_factory, await database_now(session_factory),
                                            wait_s=min(WRITERS_WAIT_SECONDS, remaining()))
        if out["waiting"]:
            return {**out, "done": False}

        async def copy() -> bool:
            if NOTE_COPIED_UPTO not in note:   # nothing is copied: all of it is below, newest first
                note[NOTE_COPIED_UPTO] = top
                await _write_note(db, note)
            first = (await db.execute(text(f"SELECT min(id) FROM {TABLE} WHERE id > :upto"),
                                      {"upto": note[NOTE_COPIED_UPTO]})).scalar() or top + 1
            await db.commit()
            while first <= top:
                below = min(first + batch_rows, top + 1)
                out["copied"] += await _copy_ids(db, TABLE, STAGED, first, below, session_factory)
                out["batches"] += 1
                note[NOTE_COPIED_UPTO] = below - 1
                await _write_note(db, note)
                first = below
                if not await between_batches():
                    return False
            while True:
                below = (await db.execute(text(f"SELECT min(id) FROM {STAGED}"))).scalar() or top + 1
                first, oldest, newest = (await db.execute(text(
                    f"SELECT min(id), min(created_at), max(created_at) FROM ("
                    f"SELECT id, created_at FROM {TABLE} WHERE id < CAST(:below AS bigint) "
                    f"ORDER BY id DESC LIMIT :rows) batch"), {"below": below, "rows": batch_rows})).one()
                await db.commit()
                if first is None or newest < cutoff:
                    return True
                out["copied"] += await _copy_ids(db, TABLE, STAGED, first, below, session_factory)
                out["batches"] += 1
                out["reached"] = oldest.isoformat()
                if not await between_batches():
                    return False

        if not await copy():
            return {**out, "done": False}
        if not await _resync_late_verdicts(db, out, run_started=run_started, batch_rows=batch_rows,
                                           between_batches=between_batches):
            return {**out, "done": False}
        return out


async def _first_id_at(db, since: datetime, top: int) -> int:
    """The smallest id of `callrecord` whose row is at or after `since`, by bisection on the
    primary key: ids and `created_at` rise together, and there is no index on `created_at` alone."""
    low, high = 0, top + 1
    while low < high:
        mid = (low + high) // 2
        row = (await db.execute(text(
            f"SELECT id, created_at FROM {TABLE} WHERE id >= :mid ORDER BY id LIMIT 1"),
            {"mid": mid})).first()
        if row is None or row.created_at >= since:
            high = mid
        else:
            low = row.id + 1
    await db.commit()
    return low


_RESYNC = text(
    f"UPDATE {STAGED} n SET hit = o.hit, verdict = o.verdict, "
    f"cost_charged_micro = o.cost_charged_micro FROM {TABLE} o "
    # Bounded on both sides, so a batch reads its id range of the staged table, not all of it.
    "WHERE o.id > :after AND o.id <= :upto AND n.id > :after AND n.id <= :upto "
    "AND n.id = o.id AND n.created_at = o.created_at "
    "AND (n.hit IS DISTINCT FROM o.hit OR n.verdict IS DISTINCT FROM o.verdict "
    "OR n.cost_charged_micro IS DISTINCT FROM o.cost_charged_micro)")


async def _resync_late_verdicts(db, out: dict, *, run_started: datetime, batch_rows: int,
                                between_batches) -> bool:
    """Give the copied rows the late `hit`/`verdict`/`cost_charged_micro` values the live table got since they were
    copied -> False when the time budget stopped it (it resumes on the next run).

    A verdict lands at most `RESYNC_LOOK_BACK` after its row (an async task's answer is kept 24 h).
    A pass covers the rows created from `RESYNC_LOOK_BACK` before the previous pass began (before
    this run, for the first) up to the top copied id, then one short pass up to the top id copied
    meanwhile. It notes its cursor after each batch (`resync_pass`), and on completion
    `resynced_upto` and `resynced_at` (when it began), which the swap reads.

    A value may have landed behind the cursor of a pass that was stopped, on a row it had read. So
    a resumed pass is followed by one from `RESYNC_LOOK_BACK` before it began, and the note says
    unfinished until that one is through."""
    note = await staged_note(db)
    top = int((await db.execute(text(f"SELECT max(id) FROM {STAGED}"))).scalar() or 0)
    await db.commit()
    unfinished = note.get(NOTE_RESYNC_PASS)
    resumed = isinstance(unfinished, dict)
    if resumed:
        began, after = unfinished["began"], int(unfinished["cursor"])
    else:
        began = run_started.isoformat()
        # No completed pass yet: the first copy began with the first run, which may be a
        # stopped one days ago, not this one.
        since = datetime.fromisoformat(
            note.get(NOTE_RESYNCED_AT) or note.get(NOTE_BACKFILL_STARTED) or began)
        after = max(await _first_id_at(db, since - RESYNC_LOOK_BACK, top) - 1, 0)
    while after < top or resumed:
        if after >= top:
            resumed, since = False, datetime.fromisoformat(began)
            began = run_started.isoformat()
            after = max(await _first_id_at(db, since - RESYNC_LOOK_BACK, top) - 1, 0)
            continue
        upto = min(after + batch_rows, top)
        result = await db.execute(_RESYNC, {"after": after, "upto": upto})
        out["resynced"] += int(result.rowcount or 0)
        await db.commit()
        after = upto
        note[NOTE_RESYNC_PASS] = {"began": began, "cursor": after}
        await _write_note(db, note)
        if (after < top or resumed) and not await between_batches():
            return False
    # One short pass up to what is copied now: rows another run copied while this pass ran.
    latest = int((await db.execute(text(f"SELECT max(id) FROM {STAGED}"))).scalar() or 0)
    if latest > after:
        result = await db.execute(_RESYNC, {"after": after, "upto": latest})
        out["resynced"] += int(result.rowcount or 0)
        await db.commit()
        after = latest
    note.pop(NOTE_RESYNC_PASS, None)
    note[NOTE_RESYNCED_UPTO], note[NOTE_RESYNCED_AT] = after, began
    await _write_note(db, note)
    return True
