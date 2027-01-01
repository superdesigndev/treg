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
whose last day is older than that is dropped (`drop_expired`), which returns its space to the operating
system and writes almost no WAL. A `DELETE` of the same rows would do neither.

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
from sqlalchemy.exc import DBAPIError

from ..config import get_settings
from ..domain.catalog import stats
from ..domain.governance.teams import CALL_RECORD_COPY_LOCK_KEY
from ..infra import clickhouse
from ..infra.db import only_one_run, own_connection, session_maker
from ..timeutil import utcnow_naive
from .tag_spend_rollup import database_now, open_writers

TABLE = "callrecord"
STAGED = "callrecord_partitioned"   # the partitioned table alembic 0165 builds, filled by `backfill`
LEGACY = "callrecord_legacy"        # the plain table after alembic 0169
WEEKS_AHEAD = 4
LOCK_TIMEOUT = "3s"
DETACH_TIMEOUT = "60s"
DROP_PAUSE_SECONDS = 5.0
# An erasure and a team deletion find the rows of a half dropped week by these, and by the primary key.
_ERASURE_INDEXES = r"\((org_id, id|call_ref)\)$"
LOOK_TIMEOUT = "10s"   # for the search of a week for calls of a day that is not `equal`: no index begins with the time
_DAY_CHECKS = """SELECT toString(day), argMax(result, (seen_at, checked_at)) FROM day_check
WHERE day >= {since:Date} AND day < {until:Date} GROUP BY day"""
# lock_not_available, query_canceled: the message is in the server's language, the code is not.
_OUT_OF_TIME = ("55P03", "57014")
# Ids are handed out before their rows commit, so a run copies only up to an id below which no row
# can still commit: it reads the highest id, then waits at most this long for every transaction
# that began before that moment to end.
WRITERS_WAIT_SECONDS = 300.0
# The staged table's comment (JSON) is what a run and the swap (alembic 0169) continue from.
# When the first run started: rows copied then can still get a late value.
NOTE_BACKFILL_STARTED = "backfill_started_at"
# Every row up to this id, down to the lowest copied one, is copied, and none can still commit there.
# The highest copied id says neither: an upgrade that stopped may have copied past an open writer.
NOTE_COPIED_UPTO = "copied_upto"
# The rows of the async tasks that ended before this moment have their late values.
NOTE_LATE_VALUES_UPTO = "late_values_upto"
# A pass over them that has not finished: when it began, and how far it got.
NOTE_LATE_VALUES_PASS = "late_values_pass"
# In the comment of `callrecord` itself, once the swap or a drop left calls out of it: see `whole_from`.
NOTE_WHOLE_FROM = "whole_from"
# A late value is written this long after its task ended, at most (it waits in the audit queue).
LATE_VALUE_LAG = timedelta(hours=1)
LATE_VALUE_STEP = timedelta(minutes=10)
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
# Alembic 0160's settings for the plain `callrecord`; a partition does not inherit its parent's.
STORAGE = ("autovacuum_vacuum_insert_scale_factor = 0, autovacuum_vacuum_insert_threshold = 5000000, "
           "autovacuum_analyze_scale_factor = 0.02, autovacuum_freeze_min_age = 0, "
           "autovacuum_vacuum_cost_delay = 10, autovacuum_vacuum_cost_limit = 200")
_NAME = re.compile(rf"^{TABLE}_w(\d{{4}})(\d{{2}})(\d{{2}})$")
DROP_LOCK_KEY = 0x63726477  # one run drops at a time (pg_try_advisory_lock); a constant no other advisory lock uses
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
    await db.execute(text(f"CREATE TABLE IF NOT EXISTS {name} (LIKE {parent} INCLUDING DEFAULTS) "
                          f"WITH ({STORAGE})"))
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


async def _uncounted(db, name: str, end: datetime) -> str | None:
    """Which stored counts still have to read calls of the week `name`, which ends at `end`. A count that
    was never begun waits for nothing: it starts at `whole_from`."""
    await db.execute(text(f"SET LOCAL statement_timeout = '{DETACH_TIMEOUT}'"))
    for cursor, job in (("callusagecursor", "usage rollup"), ("endpointstatcursor", "catalog stats")):
        if (await db.execute(text(f"SELECT EXISTS (SELECT 1 FROM {cursor} WHERE id = '{TABLE}' AND cursor_id < "
                                  f"(SELECT max(id) FROM {name}))"))).scalar():
            return f"`treg-worker {job}` has not counted all of its calls"
    # Its next run would forget a repair of a day before `whole_from`, whose wrong counts would stay. It makes
    # none of a day outside its window.
    if (await db.execute(text(
            "SELECT EXISTS (SELECT 1 FROM endpointstatdirty WHERE day >= :first AND day < :end) "
            f"AND EXISTS (SELECT 1 FROM endpointstatcursor WHERE id = '{TABLE}')"),
            {"first": max(f"{end - timedelta(weeks=1):%Y-%m-%d}", stats.window_days(utcnow_naive())), "end": f"{end:%Y-%m-%d}"})).scalar():
        return "`treg-worker catalog stats` has not repaired all of its days (repair_pending)"
    # The spend of a charge goes to the key on its call's row. A call can settle a day after it was made.
    if (await db.execute(text(
            "SELECT EXISTS (SELECT 1 FROM apikeyspendcursor c WHERE c.id = 'ledger' AND ("
            "EXISTS (SELECT 1 FROM callcharge q WHERE q.created_at < :late) OR "
            "EXISTS (SELECT 1 FROM ledgerentry l WHERE l.kind = 'settle' AND l.created_at >= c.watermark_at "
            "AND l.created_at < :late AND (l.created_at, l.id) > (c.watermark_at, c.watermark_id))))"),
            {"late": end + timedelta(days=1)})).scalar():
        return "a charge of its days waits in the queue or for `treg-worker spend rollup`"
    return None


async def _uncompared(session_factory, name: str, week: date) -> str | None:
    """Why the calls of the week `name` are not known to be in the operator's ClickHouse, or None: each day
    that has calls must be exactly `equal` in the newest row of its table `day_check`. So must the day after
    it: that one can only be compared while the calls just before it are here."""
    if not get_settings().old_calls_url:
        return None if get_settings().callrecord_retention_without_copy else (
            "no ClickHouse is configured here (TREG_OLD_CALLS_URL), and TREG_CALLRECORD_RETENTION_WITHOUT_COPY "
            "does not say that its calls may be lost")
    end = _week(week, 1)
    after = end + timedelta(days=1)
    try:
        newest = dict(await clickhouse.job_query(_DAY_CHECKS, {"since": week, "until": after}))
    except clickhouse.ClickHouseUnavailable as exc:
        return f"ClickHouse did not say whether it has its calls: {exc}"
    days = [day for day in (week + timedelta(days=n) for n in range(8)) if newest.get(str(day)) != "equal"]
    if not days:
        return None
    try:
        async with session_factory() as db:
            await db.execute(text(f"SET LOCAL statement_timeout = '{LOOK_TIMEOUT}'"))
            day = (await db.execute(text(
                f"SELECT CAST(created_at AS date) FROM (SELECT created_at FROM {name} UNION ALL SELECT created_at "
                f"FROM {TABLE} WHERE created_at >= '{end}' AND created_at < '{after}') c "
                "WHERE CAST(created_at AS date) = ANY(:days) LIMIT 1"), {"days": days})).scalar()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in _OUT_OF_TIME:
            raise
        day = days[0]     # too many rows to look through: taken to have calls
    return day and f"ClickHouse's day_check says of {day}: {newest.get(str(day), 'nothing')}"


async def drop_expired(retention_days: int, *, session_factory=session_maker) -> tuple[str | None, str | None]:
    """Drop the oldest week whose rows are all older than `retention_days` days -> (its name once it is
    gone, why it may not go). One week per run, so that the files of one are removed before the next. 0 days: none.

    A run can stop anywhere. The next one goes on, whatever `retention_days` is by then: what it finds
    detached, or half detached, with a note is only dropped further.
    1. `whole_from` moves past the week, in a transaction of its own, so a reader that no longer finds the
       week always finds the note.
    2. `DETACH PARTITION ... CONCURRENTLY`. A plain DETACH or DROP takes ACCESS EXCLUSIVE on `callrecord`,
       behind which every reader and writer waits. This one waits for older transactions, at most
       `LOCK_TIMEOUT` for each. Out of time it leaves the week invisible and "detach pending"; `FINALIZE`
       ends that.
    3. The indexes one at a time and then the table, with pauses: removing hundreds of gigabytes of files at
       once holds up other writes. An erasure looks for such weeks (`call_record_copies`), so it and the last
       step exclude each other, and the indexes it needs go with the table."""
    async with only_one_run(DROP_LOCK_KEY) as alone:
        if not alone:
            return None, None
        async with session_factory() as db:
            if await _relkind(db, TABLE) != "p":
                return None, None
            weeks = await _week_tables(db)
            whole = await whole_from(db)
        oldest_kept = utcnow_naive().date() - timedelta(days=retention_days)
        going = [week for week, (_, attached, pending) in weeks.items()
                 if (pending or not attached) and whole and _week(week, 1) <= whole.date()]
        expired = [week for week in weeks if retention_days > 0 and _week(week, 1) <= oldest_kept]
        if not (going or expired):
            return None, None
        week, begun = min(going or expired), bool(going)
        name, attached, pending = weeks[week]
        end = datetime.combine(_week(week, 1), datetime.min.time())
        kept = None
        if not begun:
            async with session_factory() as db:
                kept = await _uncounted(db, name, end)
            kept = kept or await _uncompared(session_factory, name, week)
        try:
            if not (begun or kept):
                async with session_factory() as db:
                    await db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
                    await _write_note(db, {**await staged_note(db, TABLE),
                                           NOTE_WHOLE_FROM: max(whole or end, end).isoformat()}, TABLE)
                # That can have waited for a lock, and somebody may have asked for a day again meanwhile. Of a week
                # that is out of sight already the note says from now on that its drop has begun.
                if attached and not pending:
                    kept = await _uncompared(session_factory, name, week)
            if kept:
                log.error("callrecord partition %s is past the retention and stays: %s", name, kept)
                return None, kept
            if attached:
                await _detach(name, "FINALIZE" if pending else "CONCURRENTLY")
            await _drop_indexes(name)
            async with session_factory() as db:
                await db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
                await db.execute(text(f"SET LOCAL statement_timeout = '{DETACH_TIMEOUT}'"))
                if not await lock_copy_batch(db):
                    log.warning("callrecord partition %s: a team is being deleted; the next run goes on", name)
                    return None, None
                await db.execute(text(f"DROP TABLE {name}"))
                await db.commit()
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in _OUT_OF_TIME:
                raise
            log.warning("callrecord partition %s: %s; the next run goes on", name, exc.orig)
            return None, None
    return name, None


async def _detach(name: str, how: str) -> None:
    # DETACH ... CONCURRENTLY runs as two transactions of its own, so it cannot run in one.
    async with own_connection(lock_timeout=LOCK_TIMEOUT, statement_timeout=DETACH_TIMEOUT) as connection:
        await connection.execute(text(f"ALTER TABLE {TABLE} DETACH PARTITION {name} {how}"))
    await asyncio.sleep(DROP_PAUSE_SECONDS)


async def _drop_indexes(name: str) -> None:
    async with own_connection(lock_timeout=LOCK_TIMEOUT, statement_timeout=DETACH_TIMEOUT) as connection:
        indexes = (await connection.execute(text(
            "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = to_regclass(:name) AND NOT indisprimary "
            "AND pg_get_indexdef(indexrelid) !~ :needed"), {"name": name, "needed": _ERASURE_INDEXES})).scalars().all()
        for index in indexes:
            await connection.execute(text(f"DROP INDEX {index}"))
            await asyncio.sleep(DROP_PAUSE_SECONDS)


async def maintain(*, session_factory=session_maker) -> dict:
    """One pass: the coming partitions exist, and with retention on, the oldest expired one is gone, or
    `kept` says why it may not go."""
    created = await ensure(session_factory=session_factory)
    dropped, kept = await drop_expired(get_settings().callrecord_retention_days,
                                       session_factory=session_factory)
    analyzed = await analyze_if_stale(session_factory=session_factory)
    if created or dropped or analyzed:
        log.info("callrecord partitions: created %s, dropped %s, analyzed %s", created, dropped, analyzed)
    return {"created": created, "dropped": dropped, "kept": kept, "analyzed": analyzed}


async def analyze_if_stale(*, session_factory=session_maker) -> bool:
    """ANALYZE the partitioned `callrecord` when its own row estimate is below 90 % of its
    partitions' -> whether it did. Autovacuum analyzes each partition but never the
    partitioned parent, whose statistics the planner uses for queries over all weeks. The staged
    table before the swap is analyzed by the swap itself (alembic 0169), not here."""
    async with session_factory() as db:
        if await _relkind(db, TABLE) != "p":
            return False
        own, parts = (await db.execute(text("""
            SELECT (SELECT reltuples FROM pg_class WHERE oid = to_regclass(:name)),
                   (SELECT COALESCE(SUM(GREATEST(c.reltuples, 0)), 0) FROM pg_class c
                    JOIN pg_inherits i ON i.inhrelid = c.oid
                    WHERE i.inhparent = to_regclass(:name))"""), {"name": TABLE})).one()
        await db.commit()
        stale = parts > 0 and (own or 0) < 0.9 * parts
        if stale:
            await db.execute(text(f"ANALYZE {TABLE}"))
            await db.commit()
    return stale


async def ensure_for_release() -> int:
    return len(await ensure())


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


async def has_column(db, table: str, column: str) -> bool:
    """Whether a table of call records has it. One cut off from `callrecord` before a revision lacks
    the columns added since."""
    return bool((await db.execute(text(
        "SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass(:name) AND attname = :column "
        "AND NOT attisdropped"), {"name": table, "column": column})).scalar())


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


async def staged_note(db, table: str = STAGED) -> dict:
    """The JSON note on the staged table, or on `table` (empty when there is none or it is not JSON)."""
    raw = (await db.execute(text("SELECT obj_description(to_regclass(:name), 'pg_class')"),
                            {"name": table})).scalar()
    try:
        note = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return note if isinstance(note, dict) else {}


async def whole_from(db) -> datetime | None:
    """The first UTC midnight from which `callrecord` holds every call; None when no call was ever left
    out of it, as in a plain table. The swap that replaces the plain table with the days it copied notes
    it in the table's comment, in its own transaction, and `drop_expired` before a week goes. So ask after
    reading the calls, on the primary: a day this says is whole was whole when they were read."""
    if await _relkind(db, TABLE) != "p":
        return None
    noted = (await staged_note(db, TABLE)).get(NOTE_WHOLE_FROM)
    return datetime.fromisoformat(noted) if noted else None


async def _write_note(db, note: dict, table: str = STAGED) -> None:
    # COMMENT takes no bind parameters; the note is JSON this code wrote, quotes doubled.
    literal = json.dumps(note, sort_keys=True).replace("'", "''")
    await db.execute(text(f"COMMENT ON TABLE {table} IS '{literal}'"))
    await db.commit()


async def _swap_lacks(db) -> str | None:
    """What the role of this session lacks for the swap, which renames both tables and moves the id
    sequence: better known before days of copying than after."""
    row = (await db.execute(text("""
        SELECT current_user, string_agg(DISTINCT c.oid::regclass::text, ', ')
                 FILTER (WHERE NOT pg_has_role(c.relowner, 'USAGE')),
               count(DISTINCT c.relowner),
               bool_and(has_schema_privilege(c.relnamespace, 'CREATE'))
        FROM pg_class c WHERE c.oid IN (to_regclass(:live), to_regclass(:staged),
                                        to_regclass(pg_get_serial_sequence(:live, 'id')))"""),
        {"live": TABLE, "staged": STAGED})).one()
    await db.commit()
    role, not_owned, owners, may_create = row
    if not_owned:
        return f"role {role} does not own {not_owned}, which the swap must rename"
    if owners > 1:
        return f"{TABLE}, {STAGED} and the id sequence must have one owner for the swap"
    if not may_create:
        return f"role {role} may not create tables in the schema of {TABLE}"
    return None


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
    `busy: True` and nothing done when another backfill holds the lock, or `refused` and why
    (`phase: "before_swap"`, or None when there is nothing to copy into). 0169 refuses to swap a large
    table until this has run, and again when it last ran long ago. After the swap it refuses.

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
    and last takes late `hit`/`verdict`/`cost_charged_micro` values (`_copy_late_values`). With
    `max_replica_lag` (seconds), it waits between batches while the read replica is further behind
    than that; without a replica behind the read pool it refuses (`refused`) and copies nothing.
    """
    if days < 1 or batch_rows < 1:
        raise ValueError("days and batch_rows must be >= 1")
    started = time.monotonic()
    cutoff = utcnow_naive() - timedelta(days=days)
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
        return await _backfill(out, cutoff=cutoff, batch_rows=batch_rows, pause=pause,
                               max_replica_lag=max_replica_lag, spent=spent, remaining=remaining,
                               session_factory=session_factory)


async def _backfill(out: dict, *, cutoff, batch_rows: int, pause: float, max_replica_lag: float | None,
                    spent, remaining, session_factory) -> dict:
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
        if await _relkind(db, TABLE) == "p":
            return {**out, "done": False, "refused":
                    f"{TABLE} is the partitioned table already; the backfill is for before the swap (alembic "
                    f"0169). Older calls stay in {LEGACY}, and are shown from ClickHouse (TREG_OLD_CALLS_URL)"}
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
        if lacks := await _swap_lacks(db):
            return {**out, "done": False, "refused": lacks}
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
        if not await _copy_late_values(db, out, note, between_batches):
            return {**out, "done": False}
        return out


_LATE_VALUES = text(
    f"UPDATE {STAGED} n SET hit = o.hit, verdict = o.verdict, cost_charged_micro = o.cost_charged_micro "
    f"FROM asynctaskrecord t JOIN {TABLE} o ON o.call_ref = t.call_id "
    "WHERE t.completed_at >= :since AND t.completed_at < :until "
    "AND n.id = o.id AND n.created_at = o.created_at "
    "AND (n.hit IS DISTINCT FROM o.hit OR n.verdict IS DISTINCT FROM o.verdict "
    "OR n.cost_charged_micro IS DISTINCT FROM o.cost_charged_micro)")


async def _copy_late_values(db, out: dict, note: dict, between_batches) -> bool:
    """Give the copied rows the `hit`/`verdict`/`cost_charged_micro` the live table got since they were
    copied -> False when the time budget stopped the pass (the next run goes on from the note).

    Only the end of a call's async task changes them after the row was written
    (`audit.record_async_call_terminal`), and `AsyncTaskRecord.completed_at` says when that was. So the
    rows of the tasks that ended since the first run began are compared, however old the call is."""
    while True:
        stopped = note.get(NOTE_LATE_VALUES_PASS)
        if stopped:
            began, at = (datetime.fromisoformat(stopped[key]) for key in ("began", "at"))
        else:
            began = utcnow_naive()
            at = datetime.fromisoformat(
                note.get(NOTE_LATE_VALUES_UPTO) or note[NOTE_BACKFILL_STARTED]) - LATE_VALUE_LAG
        while at < began:
            at = (await db.execute(text(
                "SELECT min(completed_at) FROM asynctaskrecord WHERE completed_at >= :at AND completed_at < :began"),
                {"at": at, "began": began})).scalar() or began
            until = min(at + LATE_VALUE_STEP, began)
            result = await db.execute(_LATE_VALUES, {"since": at, "until": until})
            out["resynced"] += int(result.rowcount or 0)
            await db.commit()
            at = until
            if at < began:
                note[NOTE_LATE_VALUES_PASS] = {"began": began.isoformat(), "at": at.isoformat()}
                await _write_note(db, note)
                if not await between_batches():
                    return False
        # What landed behind the pass while it was stopped is for the next one, which looks back from here.
        note[NOTE_LATE_VALUES_UPTO] = began.isoformat()
        note.pop(NOTE_LATE_VALUES_PASS, None)
        await _write_note(db, note)
        if not stopped:
            return True
        if not await between_batches():
            return False
