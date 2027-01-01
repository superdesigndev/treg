"""Audit writes — deferred and fire-and-forget (rule #2: never block the proxied response).

`record_call` and terminal hit corrections queue their writes and return immediately; the
response streams without waiting. One
writer task per process drains the queue in batches on one connection (a strong reference to it
is held until it finishes, otherwise the event loop may GC a bare create_task). Failures are
swallowed: an audit hiccup must never break a real call. `drain()` flushes pending writes on
shutdown / in tests.

Back-pressure (why this matters): the writer's connection comes from the BACKGROUND pool (db.py),
so a burst here can starve other background work but never real calls. Rows queue in-process, not
as pooled connections: one writer per process takes them off the queue `_BATCH` at a time and lands
inserts in batches, which is what keeps `drain()` deterministic on sqlite, where
all three makers share one engine. Under an extreme burst we DROP audit rows past `_MAX_PENDING`
rather than grow without bound — audit is best-effort; never OOM or wedge the server for it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import traceback
from collections import deque
from datetime import datetime, timedelta

from sqlalchemy import insert, select, update

from .domain.governance import call_object_jobs, call_removals
from .infra import team_guard
from .infra.catalog_stat_dirty import mark_dirty
from .infra.db import background_session_maker, commit_loss_tolerant
from .models import AsyncTaskRecord, CallRecord, Org, SearchLog, SearchMiss
from .timeutil import utcnow_naive

_pending: set[asyncio.Task] = set()
# ONE writer per process, and it writes in batches. Audit rows are single-row inserts that cost
# milliseconds each, so concurrent writers buy nothing but `background` slots, each paid per
# process and again at every deploy against the database's connection ceiling. One writer
# draining a queue in batches of `_BATCH` rows lands the same rows in fewer round trips and holds
# one connection.
_MAX_CONCURRENT_WRITES = 1
_MAX_PENDING = 5000          # shed load past this: drop the audit row rather than grow unbounded
_BATCH = 200                 # queued operations per batch; a failed batch retries one by one
_queue: deque[tuple[type, dict]] = deque()
# (org, call ref) of dropped rows whose call is kept as an object: nothing leads to it without its row,
# so it must be deleted (docs/context/architecture/archive.md, "Call objects").
_rowless: deque[tuple[int, str]] = deque()
_MAX_ROWLESS = 20_000
_PACKAGE = os.path.dirname(__file__) + os.sep
_LONG_WAIT_S = 1.0      # for an erasure, while the rows of every team wait behind the batch


class _AsyncHitUpdate:
    """Queued audit mutation, ordered with inserts on the same writer."""


# A routed call's attempts are `<ref>:r0`, `<ref>:r1`, ... started in that order while the parent
# runs, and every child row is queued before the parent's own row. `call_ref LIKE '<ref>:%'`
# cannot use `ix_callrecord_call_ref` under the database's non-C collation, so a children read is
# bounded by time instead: from the first attempt's start to the parent's row.
CHILD_ROWS_MARGIN = timedelta(minutes=2)   # a row's wait in this queue
CHILD_ROWS_MAX = timedelta(hours=1)


async def child_rows_since(db, parent: CallRecord) -> datetime:
    """The earliest `created_at` a child row of the routed `parent` can carry: the start of its
    first attempt (read by exact `call_ref`, over its index) less `CHILD_ROWS_MARGIN`, and never
    further back than `CHILD_ROWS_MAX`, which is also the answer when that attempt is not on file."""
    floor = parent.created_at - CHILD_ROWS_MAX
    first = (await db.execute(
        select(CallRecord.created_at, CallRecord.duration_ms)
        .where(CallRecord.org_id == parent.org_id, CallRecord.call_ref == f"{parent.call_ref}:r0")
        .order_by(CallRecord.id).limit(1))).first()
    if first is None or first.duration_ms is None or first.duration_ms < 0:
        return floor
    return max(floor, first.created_at - timedelta(milliseconds=first.duration_ms) - CHILD_ROWS_MARGIN)


_sem: asyncio.Semaphore | None = None
_sem_loop = None


def _get_sem() -> asyncio.Semaphore:
    """A semaphore bound to the CURRENT running loop (recreated if the loop changed — test isolation)."""
    global _sem, _sem_loop
    loop = asyncio.get_running_loop()
    if _sem is None or _sem_loop is not loop:
        _sem = asyncio.Semaphore(_MAX_CONCURRENT_WRITES)
        _sem_loop = loop
    return _sem


def record_call(
    *, org_id: int | None = None, user_email: str, tool_name: str, method: str, path: str,
    status_code: int, client: str = "", refused_by: str | None = None, telemetry: dict | None = None,
    api_key_id: int | None = None, api_key_name: str | None = None,
    api_key_prefix: str | None = None,
    async_submission: bool = False, called_at: datetime | None = None,
) -> None:
    """`called_at`: when a call with a `request_text` began, for an erasure that comes before its row.

    `telemetry` carries the marketplace/spend columns (endpoint_id, provider, credential_tier,
    cost_*_micro, duration_ms, response_bytes, params_hash) — absent for a plain tool call, where they
    stay NULL. It is still fire-and-forget: the money landed in the ledger synchronously, so losing a
    row here costs analytics, not accounting. `refused_by` marks a call TREG refused before anything
    went upstream (see models.CallRecord) — NULL whenever the provider actually answered."""
    _enqueue(CallRecord, dict(
        org_id=org_id, user_email=user_email, tool_name=tool_name,
        method=method, path=path, status_code=status_code, client=client, refused_by=refused_by,
        api_key_id=api_key_id, api_key_name=api_key_name, api_key_prefix=api_key_prefix,
        **_known_fields(CallRecord, telemetry),
        **({"_async_submission": True} if async_submission else {}),
        **({"_called_at": called_at} if called_at else {}),
    ))


def record_async_call_terminal(call_id: str, endpoint_id: str, org_id: int, *,
                               hit: bool | None = None, verdict: str | None = None,
                               charged_micro: int | None = None) -> None:
    """Queue the terminal audit correction without delaying the provider's response.

    If the insert has not landed, its task-row read supplies the durable verdict and charge. If it
    has landed, this update corrects it. Both operations use the one audit writer. A `None` field
    leaves the column as it is.
    """
    _enqueue(_AsyncHitUpdate, dict(call_id=call_id, endpoint_id=endpoint_id, org_id=org_id,
                                   hit=hit, verdict=verdict, charged_micro=charged_micro))


def _known_fields(model, telemetry: dict | None) -> dict:
    """Drop telemetry keys the model has no column for, loudly.

    `telemetry` is splatted straight into the model constructor, so ONE unknown key used to raise
    inside `_write` — where the except swallows it — and the whole row vanished with no trace. That
    is the worst possible failure for an audit table: a telemetry field added a commit before its
    migration would silently delete every row it touched. An unknown key must cost one column, never
    the row.
    """
    if not telemetry:
        return {}
    known = {k: v for k, v in telemetry.items() if k in model.model_fields}
    if len(known) != len(telemetry):
        logging.getLogger("treg.audit").warning(
            "dropping unknown %s telemetry keys %s — is a migration missing?",
            model.__name__, sorted(set(telemetry) - set(known)))
    return known


def record_search_miss(*, query: str, source: str, reason: str | None = None,
                       engine: str | None = None) -> None:
    """A catalog search that matched nothing — logged so the misses can steer ingest (see
    models.SearchMiss). On a find, `reason` says why the answer was empty and `engine` which find
    answered. Same contract as every write here: fire-and-forget, and a dropped row under load
    costs a data point, never a search response."""
    _enqueue(SearchMiss, dict(query=query[:300], source=source, reason=reason, engine=engine))


def record_search(*, query: str, source: str, org_id: int | None, user_email: str | None,
                  task: str | None = None, **fields) -> None:
    """One judged search (models.SearchLog): the page served and the judge's readings, with the
    caller's identity so a later call can be credited. `fields` are the row's other columns.
    Fire-and-forget, like every write here: a dropped row costs one sample, never a search."""
    _enqueue(SearchLog, dict(query=query[:300], source=source, org_id=org_id,
                             user_email=user_email, task=(task or "").strip()[:500] or None, **fields))


_shed = 0  # audit rows dropped by back-pressure this process; only ever grows


def _schedule(coro) -> None:
    """Run the writer as a tracked task. Shedding happens in `_enqueue`, on the queue: a shed row is
    invisible - the audit table simply has less in it - so for a table whose job is to record what
    happened, "quiet" and "quietly broken" must not look identical. The failure-evidence columns
    ride this same path, so a burst would otherwise silently lose exactly the errors someone would
    go looking for. Logged on the first drop and then every 1,000th."""
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_writer_done)


def _writer_done(task: asyncio.Task) -> None:
    """A row enqueued between the writer's last empty-queue check and this callback saw `_pending`
    still occupied and did not start a writer; start one for it here or it waits for the next call."""
    _pending.discard(task)
    if _queue and not _pending:
        _schedule(_flush())


def _enqueue(model, fields: dict) -> None:
    """Queue one row and make sure a writer is running. The shed check is on the QUEUE, which is
    where rows wait now; `_pending` holds at most the one writer task."""
    if len(_queue) >= _MAX_PENDING:
        _shed_one()
        _delete_object_of(model, fields)
        return
    _queue.append((model, fields))
    if not _pending:
        _schedule(_flush())


def _shed_one() -> None:
    global _shed
    _shed += 1
    if _shed == 1 or _shed % 1000 == 0:
        logging.getLogger("treg.audit").error(
            "audit back-pressure: %d row(s) dropped this process (pending at %d)",
            _shed, _MAX_PENDING)


def _delete_object_of(model, fields: dict) -> None:
    if model is not CallRecord or fields.get("request_text") is None or fields["org_id"] is None:
        return
    if len(_rowless) >= _MAX_ROWLESS:
        logging.getLogger("treg.audit").error("a call object without a row stays: too many wait to be deleted")
        return
    _rowless.append((fields["org_id"], fields["call_ref"]))


async def _delete_rowless() -> bool:
    """Queue the deletes of `_rowless` -> False when the database refused; they wait for the next run."""
    calls = [_rowless.popleft() for _ in range(min(_BATCH, len(_rowless)))]
    try:
        async with background_session_maker() as session:
            await _delete_objects(session, set(calls))
            await session.commit()
        return True
    except Exception as exc:  # noqa: BLE001 - tried again by the next run
        _rowless.extendleft(reversed(calls))
        logging.getLogger("treg.audit").error("deletes of %d call objects not queued: %s", len(calls), _why(exc))
        return False


async def _flush() -> None:
    """Drain the queue in batches until it is empty, then exit. One connection for the whole run.

    A batch that fails is retried row by row, so one row the database refuses (a value out of
    range, a constraint) costs that row and not the 199 around it - the failure evidence of a
    burst is exactly what such a burst must not take down with it.
    """
    async with _get_sem():
        deleting = True
        while _queue or (_rowless and deleting):
            if _rowless and deleting:
                deleting = await _delete_rowless()
            batch = [_queue.popleft() for _ in range(min(_BATCH, len(_queue)))]
            if batch and not await _write_batch(batch):
                for row in batch:
                    if not await _write_batch([row]):
                        _delete_object_of(*row)


async def _insert(session, records: list) -> None:
    """Call records go in as one INSERT that returns nothing: an ORM insert returns the new `id`,
    and a prepared statement whose result changes type (the swap to a 64-bit id) is refused by
    PostgreSQL on every later run, which a transaction pooler keeping one server statement per
    query text never clears. The other rows go through the session as before."""
    calls = [record for record in records if isinstance(record, CallRecord)]
    if calls:
        columns = [column.key for column in CallRecord.__table__.columns if column.key != "id"]
        # `inline()`: no RETURNING of the new primary key, which SQLAlchemy adds otherwise.
        await session.execute(insert(CallRecord.__table__).inline(),
                              [{key: getattr(call, key) for key in columns} for call in calls])
    others = [record for record in records if not isinstance(record, CallRecord)]
    if others:
        session.add_all(others)
        await session.flush()


async def _write_batch(rows: list[tuple[type, dict]]) -> bool:
    try:
        async with background_session_maker() as session:
            # For calls kept as objects, until the commit: an erasure of a team that stays waits for this
            # batch, or is seen by it. Before any row is locked, since the erasure locks task rows too.
            began = time.monotonic()
            await team_guard.share_all(session, {
                fields["org_id"] for model, fields in rows
                if model is CallRecord and fields.get("request_text") is not None and fields.get("org_id") is not None},
                guard=team_guard.ERASURE_GUARD)
            if (waited_s := time.monotonic() - began) >= _LONG_WAIT_S:
                logging.getLogger("treg.audit").warning("an audit batch waited %.1f s for an erasure", waited_s)
            # Lock task rows before reading their verdicts. The terminal finalizer holds the
            # same row lock while committing its verdict, so whichever side wins the race,
            # the inserted CallRecord gets the terminal hit or the later update finds it.
            async_ids = [fields["call_ref"] for model, fields in rows
                         if model is CallRecord and fields.get("_async_submission")]
            tasks = {}
            if async_ids:
                tasks = {row.call_id: row for row in (await session.execute(
                    select(AsyncTaskRecord).where(AsyncTaskRecord.call_id.in_(async_ids))
                    .with_for_update())).scalars()}
            asked = rows
            rows = await _rows_of_teams_still_there(session, asked)
            erased = await call_removals.erased(session, [
                (fields["org_id"], fields["call_ref"], fields.get("_called_at")) for model, fields in rows
                if model is CallRecord and fields.get("request_text") is not None])
            removed = await call_removals.removed(session, erased)
            await _delete_objects(session, erased)
            records = []
            dirty: set[tuple[str, str]] = set()
            for model, fields in rows:
                if model is _AsyncHitUpdate:
                    # Earlier inserts in this batch must be visible to the UPDATE.
                    if records:
                        await _insert(session, records)
                        records = []
                    judged = fields.get("hit") is not None
                    changes = {"hit": fields["hit"], "verdict": fields.get("verdict")} if judged else {}
                    if fields.get("charged_micro") is not None:
                        changes["cost_charged_micro"] = fields["charged_micro"]
                    if not changes:
                        continue
                    corrected = await session.execute(update(CallRecord).where(
                        CallRecord.call_ref == fields["call_id"],
                        CallRecord.endpoint_id == fields["endpoint_id"],
                        CallRecord.org_id == fields["org_id"],
                    ).values(**changes)
                      .returning(CallRecord.endpoint_id, CallRecord.created_at))
                    # Only a verdict changes what the endpoint's stats count; a charge alone does not.
                    if judged:
                        dirty.update((endpoint_id, created_at.strftime("%Y-%m-%d"))
                                     for endpoint_id, created_at in corrected.all())
                    continue
                values = {k: v for k, v in fields.items() if k not in ("_async_submission", "_called_at")}
                if fields.get("_async_submission") and (task := tasks.get(fields["call_ref"])) is not None:
                    values["hit"] = task.hit
                    values["verdict"] = task.verdict
                    if task.settled_micro is not None:
                        values["cost_charged_micro"] = task.settled_micro
                records.append(record := model(**values))
                if fields.get("request_text") is not None and (
                        call := (fields["org_id"], fields["call_ref"])) in erased:
                    call_removals.erase_from(record, trim=removed.get(call, False))
            await _insert(session, records)
            await mark_dirty(session, dirty)
            await (session.commit() if erased else commit_loss_tolerant(session))   # a delete may not be lost
        written = {id(fields) for _, fields in rows}
        for model, fields in asked:
            if id(fields) not in written:
                _delete_object_of(model, fields)    # the team's deletion can still fail, and the team stay
        return True
    except Exception as exc:  # noqa: BLE001 - see below
        # Swallowed on purpose, but neither silent nor local: the row is lost — that is the
        # contract — and ERROR is what puts that loss in front of someone. At WARNING it stayed
        # in the container's stdout, below the fault handler's threshold, so the only way to
        # learn that audit was dropping rows was to already suspect it and go grep.
        if len(rows) == 1:
            logging.getLogger("treg.audit").error(
                "audit write dropped for %s: %s", rows[0][0].__name__, _why(exc))
        return False


async def _delete_objects(session, calls: set[tuple[int, str]]) -> None:
    """The objects of calls that were erased before their row came, or that lost it: nothing else may know them."""
    for org_id in sorted({org_id for org_id, _ in calls}):
        await call_object_jobs.queue_deletes(
            session, org_id=org_id, call_refs=[ref for org, ref in calls if org == org_id],
            again_at=utcnow_naive() + call_object_jobs.DELETE_AGAIN_AFTER)


def _why(exc: Exception) -> str:
    """The kind of failure and where it came from. Not the exception itself: the database's message
    and SQLAlchemy's both quote the row, which holds what a customer asked."""
    driver = getattr(exc, "orig", None)
    driver = getattr(driver, "__cause__", None) or driver
    named = [type(e).__name__ for e in (exc, driver) if e is not None]
    named += [f"{key}={value}" for key in ("sqlstate", "constraint_name", "column_name")
              if (value := getattr(driver, key, None))]
    # By this package's own directory: a checkout named `treg` has the libraries under `/treg/` too.
    ours = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename.startswith(_PACKAGE)]
    named += [f"{f.filename.removeprefix(_PACKAGE)}:{f.lineno}" for f in ours[-1:]]
    return " ".join(named)


async def _rows_of_teams_still_there(session, rows: list[tuple[type, dict]]) -> list[tuple[type, dict]]:
    """The rows to write: a `CallRecord`, or a correction to one, of a team that is gone or being
    deleted is left out.

    `callrecord` names its team with no foreign key (revision 0140), so this is what the foreign
    key used to reject. Each team's audit guard (`infra/team_guard.py`) is held shared until the
    batch commits, without waiting: a deletion that started first turns it away, and one that
    starts after waits for this batch before its walk and deletes its rows. PostgreSQL only, where the foreign key was
    enforced."""
    if session.get_bind().dialect.name != "postgresql":
        return rows
    named = {fields["org_id"] for model, fields in rows
             if model in (CallRecord, _AsyncHitUpdate) and fields.get("org_id") is not None}
    if not named:
        return rows
    guarded = await team_guard.try_share(session, named, guard=team_guard.AUDIT_GUARD)
    there = set((await session.execute(select(Org.id).where(Org.id.in_(sorted(guarded)))))
                .scalars()) if guarded else set()
    if there == named:
        return rows
    kept = [(model, fields) for model, fields in rows
            if model not in (CallRecord, _AsyncHitUpdate) or fields.get("org_id") is None
            or fields["org_id"] in there]
    logging.getLogger("treg.audit").info(
        "audit rows of %d team(s) gone or being deleted left out: %d row(s)",
        len(named - there), len(rows) - len(kept))
    return kept


async def drain() -> None:
    while True:
        tasks = list(_pending)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            _pending.difference_update(tasks)
            continue
        if _queue:
            await _flush()
            continue
        if _rowless:
            await _flush()
            if _rowless:
                logging.getLogger("treg.audit").error("%d call objects without a row stay", len(_rowless))
        return
