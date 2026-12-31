"""The fire-and-forget drain discipline - audit, archive and the managed-key last-used writer
carry copies of it."""

import asyncio
import subprocess
import sys

import pytest
from sqlalchemy import select

from treg import audit

# Hand-copied implementations of the same pending-set/drain pattern, so all are pinned here:
# archive copied audit's drain BEFORE the busy-spin fix landed in audit, and the stale copy went
# on wedging CI for a day after audit was already safe; the managed-key last-used writer later
# copied the pre-fix shape again and wedged the Postgres job the same way. A shared pin is what
# keeps the copies from diverging. (module, pending set, drain function)
_DRAINS = [
    ("treg.audit", "_pending", "drain"),
    ("treg.archive", "_pending", "drain"),
    ("treg.archive_bodies", "_pending", "drain"),
    ("treg.domain.identity.api_keys", "_last_used_tasks", "drain_last_used"),
    ("treg.application.call.idempotency", "_storing", "drain"),
    ("treg.application.call_object_writer", "_pending", "drain"),
]


@pytest.mark.parametrize(("module", "pending", "drain"), _DRAINS, ids=[row[0] for row in _DRAINS])
def test_drain_exits_when_a_finished_task_lingers_in_the_pending_set(module, pending, drain):
    """The CI livelock shape: a completed task still in the pending set, its removal callback not
    yet run.

    Awaiting a gather of already-complete tasks never suspends (Python >=3.10 gather returns a done
    future eagerly), so a drain that relies on the call_soon'd discard callback spins synchronously
    forever at ~100% CPU, starving every asyncio timer and in-process watchdog. The only reliable
    referee lives outside the process, so the shape runs in a subprocess with a parent-side
    deadline: a regression fails in seconds instead of wedging the suite.
    """
    program = (
        "import asyncio, importlib\n"
        f"mod = importlib.import_module({module!r})\n"
        "async def main():\n"
        "    async def _noop():\n"
        "        return None\n"
        "    task = asyncio.create_task(_noop())\n"
        "    await task\n"
        f"    getattr(mod, {pending!r}).add(task)\n"
        f"    await getattr(mod, {drain!r})()\n"
        f"    assert not getattr(mod, {pending!r})\n"
        "asyncio.run(main())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", program], timeout=30, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-500:]


# ---- the batching writer (2026-09-07) ----------------------------------------------------------
# One writer per process, `_BATCH` rows per INSERT. What the pool budget bought must not cost rows:
# every row enqueued lands, a row the database refuses costs only itself, and shedding is the one
# loss - on the queue, where rows wait now.

from treg.infra.db import reset_db, session_maker  # noqa: E402
from conftest import seed_teams  # noqa: E402
from treg.config import get_settings  # noqa: E402
from treg.infra import team_guard  # noqa: E402
from treg.models import CallObjectPending, CallRecord, SearchMiss  # noqa: E402


async def _misses() -> list[str]:
    from sqlalchemy import select
    async with session_maker() as db:
        return sorted((await db.execute(select(SearchMiss.query))).scalars().all())


@pytest.fixture
async def clean_audit():
    await reset_db()
    await audit.drain()
    audit._queue.clear()
    yield
    await audit.drain()


async def test_a_burst_lands_in_batches_on_one_writer(clean_audit, monkeypatch):
    """More rows than one batch, enqueued at once: every one lands, and never more than one writer
    task existed to do it (the whole point - one `background` slot per process, not four)."""
    monkeypatch.setattr(audit, "_BATCH", 7)
    peak = 0
    real = audit._schedule

    def counting(coro):
        nonlocal peak
        real(coro)
        peak = max(peak, len(audit._pending))
    monkeypatch.setattr(audit, "_schedule", counting)

    for i in range(50):
        audit.record_search_miss(query=f"q{i:02d}", source="test")
    await audit.drain()
    assert await _misses() == [f"q{i:02d}" for i in range(50)]
    assert peak == 1


async def test_a_refused_row_costs_only_itself(clean_audit, monkeypatch):
    """A batch with one row the database rejects (NULL into a NOT NULL column) is retried row by
    row, so the 199 rows around it still land - the failure evidence of a burst must survive the
    burst."""
    monkeypatch.setattr(audit, "_BATCH", 10)
    for i in range(5):
        audit.record_search_miss(query=f"ok{i}", source="test")
    audit._enqueue(SearchMiss, dict(query=None, source="test"))   # the bad row, mid-batch
    for i in range(5, 9):
        audit.record_search_miss(query=f"ok{i}", source="test")
    await audit.drain()
    assert await _misses() == [f"ok{i}" for i in range(9)]


async def test_a_dropped_row_is_reported_without_what_it_holds(clean_audit, caplog):
    """SQLAlchemy quotes the parameters of a failed statement and PostgreSQL the whole failing row."""
    marker = "asked-by-a-customer"
    audit._enqueue(CallRecord, dict(org_id=None, user_email=None, tool_name="x", method="GET", path=marker,
                                    status_code=200, call_ref="r", request_text=marker, error_request=marker))
    audit._enqueue(CallRecord, dict(nothing_of_the_kind=marker, call_ref="r"))
    audit._enqueue(SearchMiss, dict(query=None, source=marker))
    await audit.drain()
    dropped = [r for r in caplog.records if r.name == "treg.audit" and r.levelname == "ERROR"]
    assert any("CallRecord: IntegrityError" in r.getMessage() and "audit.py:" in r.getMessage() for r in dropped)
    assert any("SearchMiss: IntegrityError" in r.getMessage() for r in dropped)
    assert marker not in caplog.text and not any(r.exc_info for r in dropped)


def test_the_place_of_a_failure_is_ours_when_the_libraries_lie_under_a_directory_named_treg(monkeypatch):
    monkeypatch.setattr(audit, "_PACKAGE", "/work/treg/src/treg/")
    names: dict = {}
    exec(compile("def execute():\n    raise ValueError('a value')\n",
                 "/work/treg/.venv/lib/site-packages/driver.py", "exec"), names)
    exec(compile("def write(execute):\n    execute()\n", "/work/treg/src/treg/audit.py", "exec"), names)
    with pytest.raises(ValueError) as failed:
        names["write"](names["execute"])
    assert audit._why(failed.value) == "ValueError audit.py:2"


async def test_rows_past_the_queue_bound_are_shed_not_queued(clean_audit, monkeypatch):
    monkeypatch.setattr(audit, "_MAX_PENDING", 3)
    monkeypatch.setattr(audit, "_schedule", lambda coro: coro.close())   # nothing drains meanwhile
    before = audit._shed
    for i in range(5):
        audit.record_search_miss(query=f"s{i}", source="test")
    assert len(audit._queue) == 3
    assert audit._shed - before == 2
    audit._queue.clear()


async def test_a_row_enqueued_as_the_writer_exits_still_lands(clean_audit, monkeypatch):
    """The gap between the writer's last empty-queue check and its done-callback: a row enqueued
    there sees `_pending` occupied and starts nothing. The callback must start a writer for it, or
    the row waits for the next call - forever, on a quiet server.

    The writer is made to finish inside its first step (a batch writer that never suspends), so a
    `call_soon` queued right behind that step runs after the task completed and BEFORE its done
    callbacks - exactly the gap.
    """
    landed: list[str] = []

    async def instant(rows):
        landed.extend(fields["query"] for _, fields in rows)
        return True
    monkeypatch.setattr(audit, "_write_batch", instant)

    audit.record_search_miss(query="first", source="test")
    (writer,) = audit._pending
    seen: dict = {}

    def late():
        audit.record_search_miss(query="late", source="test")
        seen["pending"] = set(audit._pending)
        seen["queued"] = len(audit._queue)
    asyncio.get_running_loop().call_soon(late)

    await writer   # resumes after the writer's done callbacks, `late` having run before them
    assert seen == {"pending": {writer}, "queued": 1}, "the late row did not hit the gap"
    # No drain: the done callback alone must have started a writer for the late row.
    assert audit._pending and writer not in audit._pending
    await asyncio.gather(*audit._pending)
    assert landed == ["first", "late"]


# ---- a dropped row whose call is kept as an object ----------------------------------------------

REF = "0123456789abcdef0123456789abcdef"


def _call(ref: str, **fields) -> None:
    audit._enqueue(CallRecord, {**dict(org_id=1, user_email="a@example.test", tool_name="x", method="GET", path="u",
                                       status_code=200, call_ref=ref, request_text=""), **fields})


async def _deletes() -> dict[str, bool]:
    from sqlalchemy import select
    async with session_maker() as db:
        return {row.call_ref: row.again_at is not None for row in (await db.execute(
            select(CallObjectPending).where(CallObjectPending.action == "delete"))).scalars()}


@pytest.fixture
async def team(clean_audit):
    await seed_teams(1)
    audit._rowless.clear()
    yield
    audit._rowless.clear()


async def test_a_shed_row_has_its_object_deleted_now_and_again(team, monkeypatch):
    monkeypatch.setattr(audit, "_MAX_PENDING", 1)
    _call(REF)
    _call(f"{REF}:r0")
    _call(f"{REF}:r1", request_text=None)      # kept the other way
    audit.record_search_miss(query="q", source="test")
    await audit.drain()
    assert await _deletes() == {f"{REF}:r0": True}


async def test_a_refused_row_has_its_object_deleted_too(team):
    _call(REF, user_email=None)
    _call(f"{REF}:r0")
    await audit.drain()
    assert await _deletes() == {REF: True}


async def test_a_delete_that_cannot_be_queued_waits_for_the_next_row(team, monkeypatch, caplog):
    real = audit.call_object_jobs.queue_deletes

    async def refuses(*_, **__):
        raise RuntimeError("no database")
    monkeypatch.setattr(audit.call_object_jobs, "queue_deletes", refuses)
    _call(REF, user_email=None)
    await audit.drain()                       # and it ends
    assert await _deletes() == {} and "1 call objects without a row stay" in caplog.text
    monkeypatch.setattr(audit.call_object_jobs, "queue_deletes", real)
    audit.record_search_miss(query="q", source="test")
    await audit.drain()
    assert await _deletes() == {REF: True}


@pytest.mark.skipif(not get_settings().database_url.startswith("postgresql"), reason="SQLite has no guard")
async def test_a_row_left_out_for_a_deletion_that_then_fails_has_its_object_deleted(team):
    async with session_maker() as deletion:
        await team_guard.exclusive(deletion, 1, guard=team_guard.AUDIT_GUARD)
        _call(REF)
        await audit.drain()
        await deletion.rollback()
    async with session_maker() as s:
        assert (await s.execute(select(CallRecord))).first() is None
    assert await _deletes() == {REF: True}


@pytest.mark.skipif(not get_settings().database_url.startswith("postgresql"), reason="SQLite has no guard")
async def test_a_row_left_out_by_a_batch_that_failed_and_written_after_keeps_its_object(team, monkeypatch):
    real = audit._insert
    async with session_maker() as deletion:
        await team_guard.exclusive(deletion, 1, guard=team_guard.AUDIT_GUARD)

        async def fails_once(session, records):
            monkeypatch.setattr(audit, "_insert", real)
            await deletion.rollback()           # the team stays
            raise RuntimeError("a row of another team")
        monkeypatch.setattr(audit, "_insert", fails_once)
        _call(REF)
        await audit.drain()
    async with session_maker() as s:
        assert (await s.execute(select(CallRecord.call_ref))).scalars().all() == [REF]
    assert await _deletes() == {}


@pytest.mark.skipif(not get_settings().database_url.startswith("postgresql"), reason="SQLite has no guard")
@pytest.mark.parametrize("text", ["q=1", None])
async def test_a_batch_that_waits_long_for_an_erasure_says_so(team, monkeypatch, caplog, text):
    monkeypatch.setattr(audit, "_LONG_WAIT_S", 0.2)
    async with session_maker() as erasure:
        await team_guard.exclusive(erasure, 1, guard=team_guard.ERASURE_GUARD)
        _call(REF, request_text=text)
        written = asyncio.create_task(audit.drain())
        await asyncio.sleep(0.4)
        assert written.done() is (text is None)         # a call kept in the tables waits for nothing
        await erasure.rollback()
    await written
    assert ("for an erasure" in caplog.text) is (text is not None)


@pytest.mark.parametrize("erased", [True, False])
async def test_a_batch_that_queues_a_delete_does_not_commit_loss_tolerantly(team, monkeypatch, erased):
    real, tolerant = audit.commit_loss_tolerant, []

    async def commit(session):
        tolerant.append(session)
        await real(session)
    monkeypatch.setattr(audit, "commit_loss_tolerant", commit)
    if erased:
        async with session_maker() as s:
            await audit.call_removals.record_calls(s, 1, unlinked=[REF], trimmed=[REF])
            await s.commit()
    _call(REF)
    await audit.drain()
    assert (await _deletes(), len(tolerant)) == (({REF: True}, 0) if erased else ({}, 1))


async def test_the_calls_that_wait_for_their_delete_are_bounded(team, monkeypatch, caplog):
    monkeypatch.setattr(audit, "_MAX_ROWLESS", 1)
    monkeypatch.setattr(audit, "_MAX_PENDING", 0)
    _call(REF)
    _call(f"{REF}:r0")
    assert list(audit._rowless) == [(1, REF)] and "too many" in caplog.text
