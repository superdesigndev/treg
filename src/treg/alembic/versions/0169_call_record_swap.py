"""the partitioned call record table takes the name `callrecord`

Revision ID: 0169
Revises: 0168
Create Date: 2026-11-18

After this revision `callrecord` is the weekly-partitioned, 64-bit table that 0165 built, and the
table it replaces is `callrecord_legacy`, which nothing writes any more but an erasure or a team
deletion. No reader changes: the name, the columns and the index names are the same.

**The history is copied before the swap, and only then.** A table that began with only its newest
rows would hide calls that are still read, and give wrong counts to what recounts a day.

- A small table (at most `_INLINE_IDS` ids from first to last) is copied here, whole.
- A larger one must be copied first by `treg-worker admin callrecord-backfill --days N`, which runs
  for as long as it needs beside live traffic. This revision refuses, changing nothing, while a call
  somebody still reads here is not copied (`_check_history`), and while more than `_MAX_CATCH_UP_IDS`
  ids were written since: run the backfill again just before the deploy.
- Calls older than the copy stay in `callrecord_legacy`, where no reader looks. That is allowed only
  where ClickHouse answers for them (`TREG_OLD_CALLS_URL`). From which day on every call is there is
  noted on the table (`call_record_partitions.whole_from`).
- What is still to be worked out from calls that stay behind must be done first: the first build of the
  spend, usage and catalog counts, and the catalog's repairs of days before the new table is whole
  (`_check_rollups`). A build that never began counts as not done.
- The new table must have every index of the old one, valid on every partition (`_check_indexes`).

The steps, of which only the last blocks anyone:

1. **Catch up** (no lock): copy the rows written since the last backfill run, in committed batches,
   each pass up to an id below which no row can still commit (`_confirmed_top`). That id is noted on
   the new table after each pass, so a run after a stop goes on from there, not from the highest id
   it finds copied: step 3 copies past open writers.
2. `ANALYZE` the new table, which has no statistics of its own.
3. **The swap**, tried for `_QUIET_WAIT_S`: wait, without queuing, until no visible session has run a
   statement on `callrecord` or its id sequence, or kept a transaction open on them, for longer than
   `_QUIET_STATEMENT_S` (a lock request queues every later statement behind the one it waits for, and the
   sequence is asked for with the table already locked); copy what came in;
   then take the locks, copy the rows still missing and the last late values, trade the names of the
   tables and their indexes, move the id sequence, repeat the grants. Audit inserts wait for this and
   then land in the new table.

**What bounds step 3.** From the locks to the commit it is one statement, so one transaction, that the
server runs by itself: `statement_timeout` is `_LOCK_BUDGET_S`, and no round trip, slow or lost client
adds to it. The commit waits for no disk and no replica (`synchronous_commit` off); the stamp after it
does, so an upgrade that ended is durable. Each request for a lock waits at most `_LOCK_TRY`. With
the locks held the work is counted before it is done (`_MAX_TAIL_IDS`, `_MAX_UNCONFIRMED_IDS`,
`_MAX_LATE_TASKS`); over a count everything is undone and the loop starts over, as when a second lock is
taken by somebody. What an attempt that had locked `callrecord` took comes off the budget of the next,
whatever ended it, and once it is spent the revision refuses. `maintenance.upgrade` runs a revision again
after a lock timeout, with the whole budget; so once an attempt held the lock, a lock timeout anywhere in
this step, such as behind an erasure, is raised as an error that is not tried again.

An autovacuum of a large table runs for hours, and PostgreSQL cancels it only for a request that
waits for `deadlock_timeout` (1 s). So SHARE UPDATE EXCLUSIVE on both tables is asked for and let go
first, with `_VACUUM_TRY`: neither an insert nor a read waits behind that weaker lock.

**Late values.** `hit`, `verdict` and `cost_charged_micro` change after a row was written only when
its async task ends (`audit.record_async_call_terminal`), and the task keeps when that was
(`asynctaskrecord.completed_at`). So the rows of the tasks that ended since the backfill last looked
(`_LATE_VALUE_LAG` earlier: the value waits in the audit queue) are compared without a lock. A task
whose values are in the copy is final and is not looked at again, so few are left for the lock.

Lock and expected duration: steps 1 and 2 take no lock a reader or a writer waits for and last as
long as the rows still to copy take, plus the `ANALYZE` (at most 15 minutes). Step 3 holds ACCESS
EXCLUSIVE on both tables for one short transaction, usually well under a second and at most
`_LOCK_BUDGET_S`. No other table is locked.

Stopped at any point, it can be run again: every batch before the swap is committed and copying a
row twice changes nothing, and the swap is one transaction. Stopped between that and the stamp, the
tables have traded names under revision 0168, which the build before runs on; the next run only stamps.

An erasure of call data rewrites the copies too (`evidence_retention.erase_for_calls`), under the
advisory lock the backfill's batches take, and a team deletion takes a second one before its last
delete of call records. The catch-up takes both around each batch, the second only tried, so a
batch commits before either reads the copies, or reads its rows after they committed; it is never
part of the swap's own transaction. That one needs neither: it copies only under ACCESS EXCLUSIVE on
`callrecord`, which neither can have touched and still be open. One that starts then waits for the swap
at its first statement on `callrecord`, and finds the tables under their new names.

A statement prepared before the swap whose result includes `callrecord.id` is refused from then on
("cached statement plan is invalid"), because that column changed type. On a direct connection the
driver prepares it again after the first refusal; behind a transaction pooler that keeps one server
statement per query text it stays refused until that server connection closes. So the audit writer
inserts call records without returning the id, and no background-pool query reads `callrecord.id`.
The API pool's readers do return it, so this revision refuses, changing nothing, while
`TREG_API_DATABASE_URL` sends that pool through a pooler and the table holds rows (a new database
has no reader yet).

SQLite has no partitions and its ids are 64-bit already: nothing to do there. An empty `callrecord`
(a new database) is dropped instead of kept as `callrecord_legacy`.

Rollback floor: the build before this revision (0164 to 0168) runs on the partitioned table
unchanged, so a rollback is code only, to that build, never the downgrade on a large table. The
downgrade puts a plain `integer` table back under the name `callrecord` and copies into it every row,
and every late value, the partitioned table holds, in statements that block every audit insert while
they run; it is meant for a small database and fails with "integer out of range" once an id has passed
2,147,483,647.
"""
import json
import math
import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta

import sqlalchemy as sa
from alembic import op
from sqlalchemy.exc import DBAPIError

from treg.config import get_settings

revision: str = "0169"
down_revision: str | Sequence[str] | None = "0168"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True  # replaces a table; see the rollback floor note

LIVE = "callrecord"
NEW = "callrecord_partitioned"
LEGACY = "callrecord_legacy"

_INLINE_IDS = 1_000_000
# Whole UTC days before today that must be copied while ClickHouse answers for older calls, with the
# shortest line there is (`old_calls_after_days` of 1); a longer line needs as many more. One of them is
# to spare, since ids and times do not rise in the same order. A task's call can settle, and be looked
# up here, a day after it was made.
_MIN_HISTORY_DAYS = 2
# More ids than this written since the last backfill run: refuse, and ask for the backfill again.
_MAX_CATCH_UP_IDS = 5_000_000
_BATCH_ROWS = 20_000
# The catch-up ends once at most this many ids are left, or after this many passes.
_LAST_PASS_IDS = 20_000
_COPY_PASSES = 6
# What the swap does under its lock; with more it lets go and copies again. New ids to copy:
_MAX_TAIL_IDS = 5_000
# ids below those among which it looks for rows that committed late:
_MAX_UNCONFIRMED_IDS = 100_000
# tasks whose late values are not in the copy yet:
_MAX_LATE_TASKS = 5_000
# and the time it may hold others up, all attempts together.
_LOCK_BUDGET_S = 3.0
_WEEKS_AHEAD = 4
# A late value is written this long after its task ended, at most (it waits in the audit queue).
_LATE_VALUE_LAG = timedelta(hours=1)
_LATE_VALUE_BATCH = 1_000
# `call_record_partitions.STORAGE`: alembic 0160's settings, which a partition does not inherit.
_STORAGE = ("autovacuum_vacuum_insert_scale_factor = 0, autovacuum_vacuum_insert_threshold = 5000000, "
            "autovacuum_analyze_scale_factor = 0.02, autovacuum_freeze_min_age = 0, "
            "autovacuum_vacuum_cost_delay = 10, autovacuum_vacuum_cost_limit = 200")
# Each lock attempt waits at most this long, so it never stalls inserts for longer.
_LOCK_TRY = "50ms"
_VACUUM_TRY = "3s"
_LOCK_RETRY_PAUSE_S = 0.05
# The swap asks for its lock only once no statement on `callrecord` has run longer than this.
_QUIET_STATEMENT_S = 0.5
_QUIET_WAIT_S = 120.0
_QUIET_POLL_S = 0.1

# `call_record_partitions.ERASURE_LOCK_KEY`: an erasure of call data holds it while it rewrites
# `callrecord` and its copies.
_ERASURE_LOCK_KEY = 0x63726572
# `domain.governance.teams.CALL_RECORD_COPY_LOCK_KEY`: a team deletion holds it shared from before
# its last delete of call records to its commit.
_TEAM_DELETION_LOCK_KEY = 0x63726564
_LOCK_COPY_BATCH_PAUSE_S = 0.2

_REFUSAL = (
    "callrecord is too large to copy during an upgrade, and callrecord_partitioned does not hold every "
    "call since {since} yet ({found}): nobody would see them after the swap. Nothing was changed by this "
    "revision. Run `treg-worker admin callrecord-backfill --days N` with N of at least {days}, then "
    "upgrade again. See docs/context/ops/deploy.md, \"Swapping the call record table\"."
)


def _scalar(bind, sql: str, **params):
    return bind.execute(sa.text(sql), params).scalar()


def _relkind(bind, table: str) -> str | None:
    return _scalar(bind, "SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:name)", name=table)


def _columns(bind) -> str:
    names = bind.execute(sa.text(
        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:name) "
        "AND attnum > 0 AND NOT attisdropped ORDER BY attnum"), {"name": LIVE}).scalars().all()
    return ", ".join(f'"{name}"' for name in names)


def _index_names(bind, table: str) -> list[str]:
    return list(bind.execute(sa.text(
        "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE i.indrelid = to_regclass(:name) ORDER BY c.relname"), {"name": table}).scalars())


def _check_indexes(bind) -> None:
    """Refuse while the new table lacks an index of the old one, or has one that is not valid: a reader
    would scan every week. An index of a partitioned table is valid once each partition has it."""
    def of(table: str) -> set[str]:
        return {"the primary key" if primary else re.sub(r" INDEX \S+ ON (ONLY )?\S+", " INDEX ON", definition)
                for primary, definition in bind.execute(sa.text(
                    "SELECT indisprimary, pg_get_indexdef(indexrelid) FROM pg_index "
                    "WHERE indrelid = to_regclass(:name)"), {"name": table})}
    invalid = bind.execute(sa.text(
        "SELECT indexrelid::regclass::text FROM pg_index WHERE NOT (indisvalid AND indisready) AND (indrelid = "
        "to_regclass(:name) OR indrelid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = "
        "to_regclass(:name))) ORDER BY 1"), {"name": NEW}).scalars().all()
    if (missing := sorted(of(LIVE) - of(NEW))) or invalid:
        raise RuntimeError(
            f"{NEW} is not ready to replace {LIVE}: missing {missing}, not valid {invalid}. Nothing was changed "
            "by this revision. Build them on every partition, attach them, then upgrade again.")


def _now(bind) -> datetime:
    return _scalar(bind, "SELECT now() AT TIME ZONE 'UTC'")


def _top(bind) -> int:
    return _scalar(bind, f"SELECT max(id) FROM {LIVE}") or 0


def _note(bind) -> dict:
    """The JSON note on the new table that the backfill and this revision continue from
    (`call_record_partitions.NOTE_*`)."""
    raw = _scalar(bind, "SELECT obj_description(to_regclass(:name), 'pg_class')", name=NEW)
    try:
        note = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return note if isinstance(note, dict) else {}


def _write_note(bind, note: dict) -> None:
    literal = json.dumps(note, sort_keys=True).replace("'", "''")
    bind.exec_driver_sql(f"COMMENT ON TABLE {NEW} IS '{literal}'")


def _start(bind) -> int:
    """The id the copy continues above, or a refusal when the history is not there."""
    cache = _scalar(bind, "SELECT seqcache FROM pg_sequence WHERE seqrelid = "
                          "to_regclass(pg_get_serial_sequence(:name, 'id'))", name=LIVE)
    if cache != 1:
        raise RuntimeError(
            f"The id sequence of callrecord has CACHE {cache}, so a session may still use a low id. "
            "Nothing was changed by this revision. Set it to CACHE 1, let every session that wrote "
            "call records reconnect, then upgrade again.")
    first, last = bind.execute(sa.text(f"SELECT min(id), max(id) FROM {LIVE}")).one()
    copied_first, copied_last = bind.execute(sa.text(f"SELECT min(id), max(id) FROM {NEW}")).one()
    if copied_first is None:
        if first is not None and last - first >= _INLINE_IDS:
            _refuse_uncopied(bind, "it is empty", _needed_since(bind))
        # 0, not `first - 1`: a row with a lower id may not have committed yet. Rows copied from here
        # on can get late values, also after an upgrade that stopped.
        _write_note(bind, {"backfill_started_at": _now(bind).isoformat(), "copied_upto": 0})
        return 0
    # A backfill of a build without this part of the note copied no id that was not confirmed.
    start = _note(bind).get("copied_upto", copied_last)
    _check_history(bind, min(copied_first, start + 1))
    if last is not None and last - max(start, first - 1) > _MAX_CATCH_UP_IDS:
        raise RuntimeError(
            f"callrecord has {last - start} ids the last backfill run did not copy (more than "
            f"{_MAX_CATCH_UP_IDS}). Nothing was changed by this revision. Run "
            "`treg-worker admin callrecord-backfill --days N` again just before the deploy, then "
            "upgrade again.")
    return start


def _needed_since(bind) -> datetime:
    """From when on every call must be copied: once the names are traded nothing reads one that is not,
    and nothing copies it any more. That is from the first call on, unless ClickHouse answers for the
    older ones (`application.old_calls.line`). Retention takes nothing off: it has dropped nothing yet."""
    settings = get_settings()
    if settings.old_calls_url:
        days = settings.old_calls_after_days - 1 + _MIN_HISTORY_DAYS
        return _now(bind).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days)
    return _scalar(bind, f"SELECT created_at FROM {LIVE} ORDER BY id LIMIT 1") - timedelta(days=1)


def _refuse_uncopied(bind, found: str, needed: datetime) -> None:
    ago = _now(bind) - needed - timedelta(minutes=1)   # `needed` was reckoned from a moment earlier
    raise RuntimeError(_REFUSAL.format(
        found=found, since=f"{needed:%Y-%m-%d}", days=math.ceil(ago / timedelta(days=1))))


def _check_history(bind, below: int) -> None:
    """Refuse while a call with an id under `below`, which the copy lacks, is needed."""
    left_out = _scalar(bind, f"SELECT created_at FROM {LIVE} WHERE id < :below ORDER BY id DESC LIMIT 1",
                       below=below)
    if left_out is not None and left_out >= (needed := _needed_since(bind)):
        _refuse_uncopied(bind, f"the copy lacks those up to {left_out:%Y-%m-%d}", needed)


def _whole_from(bind, reached: int) -> str | None:
    """The first UTC midnight from which the new table holds every call, once those above `reached` are
    copied; None when it lacks none. Ids and times do not rise in quite the same order, hence the hour."""
    left_out = _scalar(bind, f"SELECT created_at FROM {LIVE} WHERE id < (SELECT min(id) FROM {NEW}) "
                             "AND id <= :reached ORDER BY id DESC LIMIT 1", reached=reached)
    if left_out is None:
        return None
    return f"{(left_out + timedelta(hours=1)).date() + timedelta(days=1)}T00:00:00"


# What is counted from the calls: its cursor, and the job that moves it.
_ROLLUPS = (("spend history", "apikeyspendcursor", "ledger", "spend rollup"),
            ("usage history", "callusagecursor", "callrecord", "usage rollup"),
            ("catalog history", "endpointstatcursor", "callrecord", "catalog stats"))


def _check_rollups(bind, start: int) -> None:
    """Refuse while a stored count still needs a call that the new table will not have: afterwards a first
    history would have a gap in it, and a day marked for repair would keep its wrong counts. A cursor that
    is not there is a history still to build."""
    if (whole_from := _whole_from(bind, start)) is None:
        return
    day = whole_from[:10]
    undone = [f"the first {what} is not complete (run `treg-worker {job}` until it prints caught_up: true)"
              for what, cursor, name, job in _ROLLUPS if not _scalar(
                  bind, f"SELECT EXISTS (SELECT 1 FROM {cursor} WHERE id = :name AND caught_up_at IS NOT NULL)",
                  name=name)]
    if repairs := _scalar(bind, "SELECT count(*) FROM endpointstatdirty WHERE day < :day", day=day):
        undone.append(f"{repairs} catalog days before then wait for a repair (run `treg-worker catalog stats` "
                      "until it prints repair_pending: 0)")
    if undone:
        raise RuntimeError(f"Refusing the callrecord swap, which leaves calls before {day} behind: "
                           + " and ".join(undone) + ". Nothing was changed by this revision. Then upgrade again.")


def _create_partitions(bind, after: int) -> None:
    """One partition per week (Monday to Monday), from the week of the oldest row still to copy to a
    few ahead. The oldest by `created_at`, not the lowest id: an id is handed out before its row
    commits, and a row may carry an older timestamp than rows with lower ids. Yesterday's week is
    always there, for a row written just after midnight."""
    today = _now(bind).date()
    oldest = _scalar(bind, f"SELECT min(created_at) FROM {LIVE} WHERE id > :after", after=after)
    first = min(oldest.date() if oldest else today, today - timedelta(days=1))
    begin = first - timedelta(days=first.weekday())
    last = today - timedelta(days=today.weekday()) + timedelta(weeks=_WEEKS_AHEAD)
    while begin <= last:
        end = begin + timedelta(weeks=1)
        bind.execute(sa.text(
            f"CREATE TABLE IF NOT EXISTS callrecord_w{begin:%Y%m%d} PARTITION OF {NEW} "
            f"FOR VALUES FROM ('{begin}') TO ('{end}')"))
        begin = end
    for name in bind.execute(sa.text(
            "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_inherits i ON i.inhrelid = c.oid "
            "WHERE i.inhparent = to_regclass(:name) AND c.reloptions IS NULL"), {"name": NEW}).scalars().all():
        bind.execute(sa.text(f"ALTER TABLE {name} SET ({_STORAGE})"))


def _copy_batch(bind, copy, batch: dict) -> None:
    """One committed catch-up batch (autocommit), under the two locks a backfill batch takes. The
    second is only tried: when a team deletion holds it both are let go, and the batch starts again,
    since a deletion can wait for an erasure and an erasure for the first lock."""
    erasure, deletion = {"key": _ERASURE_LOCK_KEY}, {"key": _TEAM_DELETION_LOCK_KEY}
    deadline = time.monotonic() + _QUIET_WAIT_S
    while True:
        bind.execute(sa.text("SELECT pg_advisory_lock(:key)"), erasure)
        try:
            if _scalar(bind, "SELECT pg_try_advisory_lock(:key)", **deletion):
                try:
                    bind.execute(copy, batch)
                    return
                finally:
                    bind.execute(sa.text("SELECT pg_advisory_unlock(:key)"), deletion)
        finally:
            bind.execute(sa.text("SELECT pg_advisory_unlock(:key)"), erasure)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Refusing the callrecord swap: a team deletion stayed open for "
                               f"{_QUIET_WAIT_S:.0f} s. Upgrade again once it has ended.")
        time.sleep(_LOCK_COPY_BATCH_PAUSE_S)


def _copy_range(bind, columns: str, after: int, upto: int) -> None:
    """Copy the rows visible now with `after < id <= upto` in committed batches (autocommit)."""
    copy = sa.text(f"INSERT INTO {NEW} ({columns}) SELECT {columns} FROM {LIVE} "
                   "WHERE id > :after AND id <= :upto ON CONFLICT DO NOTHING")
    first = _scalar(bind, f"SELECT min(id) FROM {LIVE} WHERE id > :after", after=after)
    if first is None:
        return
    for start in range(first - 1, upto, _BATCH_ROWS):
        _copy_batch(bind, copy, {"after": start, "upto": min(start + _BATCH_ROWS, upto)})


# As `application/tag_spend_rollup.py`: a session this role may not see (no `pg_read_all_stats`)
# cannot be shown to have ended its transaction, so it counts, and so does one with
# `track_activities` off.
_OPEN_BEFORE = sa.text(
    "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
    "AND pid <> pg_backend_pid() AND (backend_type IS NULL OR "
    "(backend_type = 'client backend' AND (xact_start < :began OR state = 'disabled'))) ORDER BY pid")


def _confirmed_top(bind, reached: int, deadline: float) -> int:
    """The highest id, once no row at or below it can still commit (autocommit). An id is handed
    out before its row commits, in the order of the ids (`CACHE 1`), so that is when every
    transaction that began before the id was read has ended. Refuses at `deadline`. Everything up
    to `reached` was confirmed before."""
    top = _top(bind)
    if top <= reached:
        return reached
    began = _scalar(bind, "SELECT clock_timestamp()")
    while True:
        still = bind.execute(_OPEN_BEFORE, {"began": began}).scalars().all()
        if not still:
            return top
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Refusing the callrecord swap: sessions {still} kept a transaction open, or hide it "
                "(this role needs pg_read_all_stats, and they track_activities on), for "
                f"{_QUIET_WAIT_S:.0f} s; a row one of "
                "them commits late would be left out of the new table. End them and upgrade again.")
        time.sleep(_QUIET_POLL_S)


def _catch_up(bind, columns: str, reached: int, deadline: float | None = None) -> int:
    """Copy the ids above `reached` and return the id the copy reached, below which no row is
    missing; it is noted, for a run after this one. Each pass copies what was written during the pass
    before it, so the passes shrink to what is written while the oldest open transaction ends.
    `deadline` bounds the waits for older transactions; without one, each wait has `_QUIET_WAIT_S`."""
    for _ in range(_COPY_PASSES):
        top = _confirmed_top(bind, reached, deadline or time.monotonic() + _QUIET_WAIT_S)
        _copy_range(bind, columns, reached, top)
        reached = top
        _write_note(bind, {**_note(bind), "copied_upto": reached})
        if _top(bind) - reached <= _LAST_PASS_IDS:
            break
    return reached


# Of a set of calls, `{refs}`.
_LATE_VALUES = (
    f"UPDATE {NEW} n SET hit = o.hit, verdict = o.verdict, cost_charged_micro = o.cost_charged_micro "
    f"FROM {LIVE} o WHERE o.call_ref = ANY({{refs}}) AND n.id = o.id AND n.created_at = o.created_at "
    "AND (n.hit IS DISTINCT FROM o.hit OR n.verdict IS DISTINCT FROM o.verdict "
    "OR n.cost_charged_micro IS DISTINCT FROM o.cost_charged_micro)")
# The tasks whose copied row has what the task ended with. A task ends once, and one statement writes its
# values; it leaves `hit` and `verdict` alone when the task has no hit.
_FINAL = "pg_temp.callrecord_swap_final"
_ADD_FINAL = sa.text(
    f"INSERT INTO {_FINAL} SELECT t.call_id FROM asynctaskrecord t JOIN {LIVE} o ON o.call_ref = t.call_id "
    f"JOIN {NEW} n ON n.id = o.id AND n.created_at = o.created_at WHERE t.call_id = ANY(:refs) "
    "AND n.cost_charged_micro = t.settled_micro AND (t.hit IS NULL OR n.hit = t.hit) ON CONFLICT DO NOTHING")


def _late_tasks(since: datetime) -> str:
    """The calls whose task ended at or after `since`, but those whose values are in the copy."""
    return (f"SELECT t.call_id FROM asynctaskrecord t WHERE t.completed_at >= '{since.isoformat()}'::timestamp "
            f"AND NOT EXISTS (SELECT 1 FROM {_FINAL} f WHERE f.call_id = t.call_id)")


def _late_values(bind, since: datetime) -> datetime:
    """Give the copied rows of the tasks that ended at or after `since` their late values, note the
    tasks that need no other look, and return where the next pass starts."""
    began = _now(bind)
    refs = bind.exec_driver_sql(_late_tasks(since)).scalars().all()
    for start in range(0, len(refs), _LATE_VALUE_BATCH):
        batch = {"refs": refs[start:start + _LATE_VALUE_BATCH]}
        bind.execute(sa.text(_LATE_VALUES.format(refs=":refs")), batch)
        bind.execute(_ADD_FINAL, batch)
    return began - _LATE_VALUE_LAG


def _late_since(bind) -> datetime:
    """From when on a late value may be missing in the copy: since the backfill last looked, or since
    the first row was copied. Not the `resynced_at` an older build noted: it passed old calls over."""
    note = _note(bind)
    noted = note.get("late_values_upto") or note.get("backfill_started_at")
    return datetime.fromisoformat(noted) - _LATE_VALUE_LAG if noted else datetime.min


_LONG_STATEMENTS = sa.text("""
    SELECT DISTINCT a.pid
    FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE l.relation IN (to_regclass(:name), to_regclass(pg_get_serial_sequence(:name, 'id'))) AND l.granted AND a.pid <> pg_backend_pid()
      AND a.backend_type IS DISTINCT FROM 'autovacuum worker'
      AND ((a.state = 'active' AND clock_timestamp() - a.query_start > make_interval(secs => :limit))
        OR (a.state LIKE 'idle in transaction%'
            AND clock_timestamp() - a.state_change > make_interval(secs => :limit))
        OR clock_timestamp() - a.xact_start > make_interval(secs => :limit))
""")


_VACUUMS = sa.text(
    "SELECT relid::regclass::text, pid, phase FROM pg_stat_progress_vacuum WHERE relid = to_regclass(:live) "
    "OR relid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = to_regclass(:new)) ORDER BY pid")


def _vacuum_note(bind) -> str:
    """The refusal's hint when a VACUUM of either table runs: one started by hand, or an autovacuum that
    prevents wraparound, is not cancelled by a waiting lock request, so the swap must wait for it.
    Without `pg_read_all_stats` PostgreSQL hides the `relid` of other roles' rows, autovacuum's
    included, so no hint does not mean no vacuum: checking for one stays an operator step."""
    vacuums = bind.execute(_VACUUMS, {"live": LIVE, "new": NEW}).all()
    if not vacuums:
        return ""
    running = ", ".join(f"of {table}: pid {pid}, {phase}" for table, pid, phase in vacuums)
    return f" A VACUUM is running ({running}); let it finish (pg_stat_progress_vacuum) before upgrading again."


def _wait_until_quiet(bind, table: str, deadline: float) -> None:
    """Return once no visible session holds a lock on `table` or its id sequence through a statement or
    a transaction older than `_QUIET_STATEMENT_S`; refuse at `deadline`. An autovacuum does not count:
    `_take_locks` makes PostgreSQL cancel it. Sessions of other roles show no `query_start` without
    `pg_read_all_stats` and are not waited for."""
    while True:
        # Inside a transaction PostgreSQL keeps serving the first pg_stat_activity it read; without
        # this every poll would see the sessions as they were at the first one.
        bind.execute(sa.text("SELECT pg_stat_clear_snapshot()"))
        busy = bind.execute(_LONG_STATEMENTS, {"name": table, "limit": _QUIET_STATEMENT_S}).scalars().all()
        if not busy:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Refusing the callrecord swap: sessions {sorted(busy)} kept a statement on {table} "
                f"or its id sequence open for more than {_QUIET_STATEMENT_S} s throughout {_QUIET_WAIT_S:.0f} s; a "
                "lock request would queue every audit insert behind them. Pause the jobs that read "
                "callrecord (rollups, reports) and upgrade again." + _vacuum_note(bind))
        time.sleep(_QUIET_POLL_S)


def _rename(bind, table: str, to: str) -> list[str]:
    """The statements that rename a table and its indexes. Index names carry their table's name: `callrecord` owns
    `ix_callrecord_*`, the partitioned table before the swap `ix_callrecord_partitioned_*`, and
    the legacy table `ix_callrecord_*_legacy`."""
    statements = []
    for name in _index_names(bind, table):
        if name == f"{table}_pkey":
            renamed = f"{to}_pkey"
        elif to == LEGACY:
            renamed = f"{name}_legacy"
        elif table == LEGACY:
            renamed = name.removesuffix("_legacy")
        else:
            renamed = name.replace(f"ix_{table}_", f"ix_{to}_", 1)
        statements.append(f'ALTER INDEX "{name}" RENAME TO "{renamed}"')
    return [*statements, f"ALTER TABLE {table} RENAME TO {to}"]


def _grants(bind, table: str) -> list[tuple[str, str, str | None, bool]]:
    return bind.execute(sa.text("""
        SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END,
               a.privilege_type, NULL::text, a.is_grantable
        FROM pg_class c, aclexplode(c.relacl) a
        WHERE c.oid = to_regclass(:name) AND a.grantee <> c.relowner
        UNION ALL
        SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END,
               a.privilege_type, quote_ident(t.attname), a.is_grantable
        FROM pg_attribute t, aclexplode(t.attacl) a
        WHERE t.attrelid = to_regclass(:name) AND t.attnum > 0 AND NOT t.attisdropped
    """), {"name": table}).all()


def _repeat_grants(bind, source: str, target: str) -> list[str]:
    """The statements that give `target` the grants of `source` and no others: a role that may read some
    columns of the old table must not get the rest through the database's default privileges."""
    revoked = [f"REVOKE ALL ON {target} FROM {grantee}" for grantee in {grant[0] for grant in _grants(bind, target)}]
    return revoked + [
        f"GRANT {f'{privilege} ({column})' if column else privilege} ON {target} TO {grantee}"
        + " WITH GRANT OPTION" * grantable for grantee, privilege, column, grantable in _grants(bind, source)]


@contextmanager
def _statement_timeout(bind, value: str) -> Iterator[None]:
    """Another limit for each statement of the block (autocommit)."""
    before = _scalar(bind, "SHOW statement_timeout")
    bind.exec_driver_sql(f"SET statement_timeout = '{value}'")
    try:
        yield
    finally:
        bind.exec_driver_sql(f"SET statement_timeout = '{before}'")


def _as_one(statements: list[str]) -> str:
    """One statement that runs them all. Each sees what was committed before it began."""
    return "DO $swap$ DECLARE top bigint; late text[]; BEGIN " + "; ".join(statements) + "; END $swap$"


def _end_autovacuum(bind) -> None:
    """Wait for a lock that conflicts with an autovacuum of either table long enough for PostgreSQL to
    cancel it. Nothing waits behind this lock, and it is let go at once."""
    bind.exec_driver_sql(_as_one([f"SET LOCAL lock_timeout = '{_VACUUM_TRY}'",
                                  f"LOCK TABLE {NEW}, {LIVE} IN SHARE UPDATE EXCLUSIVE MODE"]))


def _take_locks() -> list[str]:
    """ACCESS EXCLUSIVE on both tables and their partitions. The new one first: nothing else uses it."""
    return [f"SET LOCAL lock_timeout = '{_LOCK_TRY}'",
            f"LOCK TABLE {NEW} IN ACCESS EXCLUSIVE MODE", f"LOCK TABLE {LIVE} IN ACCESS EXCLUSIVE MODE"]


_TOO_MUCH = "callrecord swap: more came in than may be copied under the lock"
_SECOND_LOCK = "callrecord swap: another lock was taken while callrecord was locked"


def _copy_under_lock(columns: str, reached: int, copied: int, late_since: datetime) -> list[str]:
    """Every row above `reached` that is not in the new table: the tail, and rows that committed
    after a copy had passed their id. No writer is left, and none can commit a row at or below
    `reached` any more (`_confirmed_top`), so nothing is missed. The same for late values. No plan may
    read a whole table, whatever the statistics say, or spend time on being compiled."""
    return [
        *(f"SET LOCAL {setting} = off" for setting in ("enable_seqscan", "enable_hashjoin", "enable_mergejoin", "jit")),
        f"top := (SELECT max(id) FROM {LIVE})",
        f"late := ARRAY({_late_tasks(late_since)} LIMIT {_MAX_LATE_TASKS + 1})",
        f"IF top - {copied} > {_MAX_TAIL_IDS} OR top - {reached} > {_MAX_UNCONFIRMED_IDS} "
        f"OR cardinality(late) > {_MAX_LATE_TASKS} THEN RAISE EXCEPTION '{_TOO_MUCH}'; END IF",
        f"INSERT INTO {NEW} ({columns}) SELECT {columns} FROM {LIVE} o WHERE o.id > {reached} AND NOT EXISTS "
        f"(SELECT 1 FROM {NEW} n WHERE n.id = o.id AND n.created_at = o.created_at)",
        _LATE_VALUES.format(refs="late")]


def _trade_names(bind, reached: int) -> list[str]:
    sequence = _scalar(bind, f"SELECT pg_get_serial_sequence('{LIVE}', 'id')")
    whole_from = _whole_from(bind, reached)   # `call_record_partitions.whole_from` reads it
    note = f"'{json.dumps({'whole_from': whole_from})}'" if whole_from else "NULL"
    return [
        *_repeat_grants(bind, LIVE, NEW), f"COMMENT ON TABLE {NEW} IS {note}",
        *_rename(bind, LIVE, LEGACY), *_rename(bind, NEW, LIVE),
        f"ALTER SEQUENCE {sequence} OWNED BY {LIVE}.id",
        f"IF EXISTS (SELECT 1 FROM {LEGACY}) THEN ALTER TABLE {LEGACY} ALTER COLUMN id DROP DEFAULT; "
        f"ELSE DROP TABLE {LEGACY}; END IF"]


def _swap_under_lock(bind, columns: str, reached: int, copied: int, late_since: datetime,
                     names: list[str], budget_s: float) -> str | None:
    """All that keeps others waiting, as one statement and one transaction (autocommit) -> None when it
    is done, or why not: then all of it is undone and nothing is locked.

    The server runs it to its end or to `budget_s`, whatever this client does meanwhile. Its commit waits
    for no disk and no replica; the revision's stamp, committed after it, does."""
    work = "; ".join([*_copy_under_lock(columns, reached, copied, late_since), *names])
    swap = _as_one(["SET LOCAL synchronous_commit = off", *_take_locks(),
                    f"BEGIN {work}; EXCEPTION WHEN lock_not_available THEN RAISE EXCEPTION '{_SECOND_LOCK}'; END"])
    try:
        with _statement_timeout(bind, f"{math.ceil(budget_s * 1000)}ms"):
            bind.exec_driver_sql(swap)
    except DBAPIError as exc:
        for reason in ("lock timeout", "statement timeout", _TOO_MUCH, _SECOND_LOCK):
            if reason in str(exc.orig or exc):
                return reason
        raise
    return None


def _swap(bind, columns: str, reached: int) -> None:
    """`_try_swap`, but no lock timeout leaves it once it held the lock: `maintenance.upgrade` would run
    the revision again, with the whole budget."""
    held: list[float] = []
    try:
        _try_swap(bind, columns, reached, held)
    except DBAPIError as exc:
        if held and "lock timeout" in str(exc.orig or exc):
            raise RuntimeError(
                f"Refusing the callrecord swap: it had held its lock for {sum(held):.1f} s in all, then waited too "
                "long for another one, such as that of an erasure. The lock is free, and nothing but the copy was "
                "changed by this revision. Upgrade again once the other work has ended.") from exc
        raise


def _try_swap(bind, columns: str, reached: int, held: list[float]) -> None:
    """Copy what came in, then try the lock; until it is done, or the time for either is over (autocommit).
    `held` gets the seconds of each attempt that had locked `callrecord`."""
    deadline = time.monotonic() + _QUIET_WAIT_S
    bind.exec_driver_sql("CREATE TEMP TABLE IF NOT EXISTS callrecord_swap_final (call_id text PRIMARY KEY)")
    # Read once and before: between two reports the lock may be free for a few milliseconds only.
    copied, late_since, names = reached, _late_since(bind), _trade_names(bind, reached)
    while True:
        if _top(bind) - reached > _MAX_UNCONFIRMED_IDS:
            reached = _catch_up(bind, columns, reached, deadline)
        _wait_until_quiet(bind, LIVE, deadline)
        # Not confirmed, and not noted: waiting for older transactions takes as long as the longest
        # of them, and under steady traffic more would come in meanwhile than the lock may wait for.
        top = _top(bind)
        _copy_range(bind, columns, max(copied, reached), top)
        copied = top
        late_since = _late_values(bind, late_since)
        # The wait for quiet can take long: past the limit, confirm first and do not ask for the lock.
        if copied - reached <= _MAX_UNCONFIRMED_IDS:
            try:
                _end_autovacuum(bind)
            except DBAPIError as exc:
                if "lock timeout" not in str(exc.orig or exc):
                    raise
            else:
                began = time.monotonic()
                why = _swap_under_lock(bind, columns, reached, copied, late_since, names,
                                       _LOCK_BUDGET_S - sum(held))
                if why is None:
                    return
                if why != "lock timeout":   # that one never held `callrecord`
                    held.append(time.monotonic() - began)
                if why == "statement timeout" or sum(held) >= _LOCK_BUDGET_S:
                    raise RuntimeError(
                        f"Refusing the callrecord swap: it held its lock for {_LOCK_BUDGET_S:.0f} s in all and was "
                        "not done. The lock is free, and nothing but the copy was changed by this revision. Do not "
                        "try again at once: calls waited. Find what was slow, or choose a quieter hour.")
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Refusing the callrecord swap: for {_QUIET_WAIT_S:.0f} s each attempt found a lock taken "
                f"for {_LOCK_TRY}, or more to copy under it than {_MAX_TAIL_IDS} new ids, "
                f"{_MAX_UNCONFIRMED_IDS} unconfirmed ones or {_MAX_LATE_TASKS} late values. Pause the jobs that "
                "read callrecord, or choose a quieter hour, and upgrade again." + _vacuum_note(bind))
        time.sleep(_LOCK_RETRY_PAUSE_S)


def _analyze(bind) -> None:
    """The new table holds weeks of rows and has no statistics of its own."""
    with _statement_timeout(bind, "15min"):
        bind.execute(sa.text(f"ANALYZE {NEW}"))


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or _relkind(bind, LIVE) == "p":
        return
    if get_settings().api_database_url and _scalar(bind, f"SELECT EXISTS (SELECT 1 FROM {LIVE})"):
        raise RuntimeError(
            "TREG_API_DATABASE_URL sends the API pool through a pooler, which would keep "
            "refusing every prepared statement that returns callrecord.id once its type "
            "changes. Nothing was changed by this revision. Unset it, release, upgrade again, "
            "and set it back after the swap.")
    columns = _columns(bind)
    # Each statement commits by itself: a transaction kept open here would itself hold rows an erasure or
    # a team deletion cannot see.
    with op.get_context().autocommit_block():
        _check_indexes(bind)
        start = _start(bind)
        _check_rollups(bind, start)
        _create_partitions(bind, start)
        reached = _catch_up(bind, columns, start)
        _analyze(bind)
        _swap(bind, columns, reached)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or _relkind(bind, LIVE) != "p":
        return
    columns = _columns(bind)
    sequence = _scalar(bind, f"SELECT pg_get_serial_sequence('{LIVE}', 'id')")
    bind.execute(sa.text(f"LOCK TABLE {LIVE} IN ACCESS EXCLUSIVE MODE"))
    if _relkind(bind, LEGACY) is None:
        bind.execute(sa.text(f"CREATE TABLE {LEGACY} (LIKE {LIVE} INCLUDING DEFAULTS)"))
        bind.execute(sa.text(f"ALTER TABLE {LEGACY} ALTER COLUMN id TYPE integer"))
        bind.execute(sa.text(f"ALTER TABLE {LEGACY} ADD CONSTRAINT {LEGACY}_pkey PRIMARY KEY (id)"))
        for name in _index_names(bind, LIVE):
            if name != f"{LIVE}_pkey":
                definition = _scalar(bind, "SELECT pg_get_indexdef(to_regclass(:name))", name=name)
                bind.execute(sa.text(
                    definition.replace(f"INDEX {name} ON ONLY ", f"INDEX {name}_legacy ON ", 1)
                    .replace(f".{LIVE} ", f".{LEGACY} ", 1)))
    bind.execute(sa.text(
        f"UPDATE {LEGACY} l SET hit = c.hit, verdict = c.verdict, cost_charged_micro = c.cost_charged_micro "
        f"FROM {LIVE} c WHERE c.id = l.id AND (l.hit IS DISTINCT FROM c.hit OR "
        "l.verdict IS DISTINCT FROM c.verdict OR l.cost_charged_micro IS DISTINCT FROM c.cost_charged_micro)"))
    bind.execute(sa.text(
        f"INSERT INTO {LEGACY} ({columns}) SELECT {columns} FROM {LIVE} c "
        f"WHERE NOT EXISTS (SELECT 1 FROM {LEGACY} l WHERE l.id = c.id)"))
    for statement in (*_repeat_grants(bind, LIVE, LEGACY), *_rename(bind, LIVE, NEW), *_rename(bind, LEGACY, LIVE)):
        bind.exec_driver_sql(statement)
    bind.execute(sa.text(f"ALTER TABLE {LIVE} ALTER COLUMN id SET DEFAULT nextval('{sequence}')"))
    bind.execute(sa.text(f"ALTER SEQUENCE {sequence} OWNED BY {LIVE}.id"))
