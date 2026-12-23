"""Archive row retention: whole questions no one asked for go, with their snapshots, marks and
orphaned objects; everything something still needs stays (docs/context/architecture/archive.md,
"Row retention")."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import time
from datetime import timedelta
from importlib.resources import files

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from httpx import AsyncClient
from sqlalchemy import select, text

from treg import archive, archive_bodies, bootstrap, worker
from treg.application import archive_retention
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.governance import archive_objects, teams
from treg.infra.db import session_maker
from treg.models import (
    ArchiveEndpointStat, ArchiveKey, ArchiveKeyOrg, ArchiveObjectPending, ArchiveRetentionCursor,
    ArchiveSnapshot,
    IdempotentCall,
)
from treg.timeutil import utcnow_naive
from tests.fake_object_store import MemoryObjectStore
from tests.test_archive import EP, platform_on, serve  # noqa: F401 - fixtures


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def _key(name: str, *, age_days: float, asked_days: float | None = None,
               endpoint: str = EP, policy: str = "transient", req_url: str | None = None,
               bodies: tuple[tuple[str, str | None], ...] = (("a", None),)) -> int:
    """One key created `age_days` ago, last asked `asked_days` ago (default: when created), with
    one snapshot per `(body name, body_storage)`; a dedup chain like the recorder writes it."""
    now = utcnow_naive()
    created = now - timedelta(days=age_days)
    asked = now - timedelta(days=age_days if asked_days is None else asked_days)
    async with session_maker() as s:
        key = ArchiveKey(key_hash=_h(name), endpoint_id=endpoint, provider="tikhub", policy=policy,
                         fetched_at=created, created_at=created, last_requested_at=asked,
                         req_method="GET", req_url=req_url or f"https://api.tikhub.io/x?q={name}")
        s.add(key)
        await s.flush()
        carrier = None
        for version, (body, storage) in enumerate(bodies, start=1):
            raw = body.encode()
            snap = ArchiveSnapshot(key_id=key.id, version=version, content_hash=_h(body),
                                   size_bytes=len(raw), fetched_at=created, body_storage=storage)
            if storage in (None, "db", "both"):
                if carrier is not None and carrier[1] == _h(body):
                    snap.body_of = carrier[0]
                else:
                    snap.body = raw
            s.add(snap)
            await s.flush()
            if snap.body is not None:
                carrier = (snap.id, _h(body))
        key.result_state, key.result_snapshot_id = "found", snap.id
        await s.commit()
        return int(key.id)


async def _mark(name: str, *, org_id: int = 1, days_ago: float = 40) -> None:
    at = utcnow_naive() - timedelta(days=days_ago)
    async with session_maker() as s:
        s.add(ArchiveKeyOrg(org_id=org_id, key_hash=_h(name), first_call_at=at, last_call_at=at))
        await s.commit()


async def _left() -> tuple[set[str], int, int]:
    async with session_maker() as s:
        keys = set((await s.execute(select(ArchiveKey.key_hash))).scalars().all())
        snaps = len((await s.execute(select(ArchiveSnapshot.id))).all())
        marks = len((await s.execute(select(ArchiveKeyOrg.key_hash))).all())
    return keys, snaps, marks


@pytest.fixture
def retention_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_retention_enabled", True)
    monkeypatch.setattr(get_settings(), "archive_retention_pause_s", 0)
    monkeypatch.setattr(archive_retention, "MIN_OBJECT_GRACE_S", 0)   # tests make objects due at once


@pytest.fixture
def store():
    s = MemoryObjectStore()
    bootstrap.configure_archive_object_store(s)
    yield s
    bootstrap.configure_archive_object_store(None)


async def test_a_question_no_one_asked_for_goes_whole_and_everything_still_needed_stays(
        clients: AsyncClient, retention_on, monkeypatch):
    # An own-account row never archives, whatever its `cache` says.
    other_ep = next(e for e, row in catalog_store.load().by_id.items()
                    if e != EP and row.get("scope") != "own_account")
    monkeypatch.setitem(catalog_store.load().by_id[other_ep], "cache", "archive")
    await _key("dormant", age_days=40, bodies=(("a", None), ("a", None), ("b", None)))
    await _mark("dormant", org_id=1)
    await _mark("dormant", org_id=2)
    await _key("never-asked", age_days=40, asked_days=None)
    async with session_maker() as s:            # NULL demand: a key only treg itself fetched
        key = (await s.execute(select(ArchiveKey).where(ArchiveKey.key_hash == _h("never-asked")))).scalar_one()
        key.last_requested_at = None
        await s.commit()
    await _key("asked-lately", age_days=40, asked_days=3)
    await _key("young", age_days=5)
    await _key("archive-recorded", age_days=40, policy="archive")
    await _key("archive-now", age_days=40, endpoint=other_ep)
    await _key("terminal", age_days=40, req_url="treg://asynctasks/call-1")
    await _key("paid-lately", age_days=40)
    await _mark("paid-lately", days_ago=2)
    await _key("retry-row", age_days=40)
    async with session_maker() as s:
        s.add(IdempotentCall(org_id=1, membership_id=1, key="k", status="done",
                             expires_at=utcnow_naive() + timedelta(hours=12),
                             archive_key_hash=_h("retry-row"), archive_content_hash=_h("a")))
        s.add(ArchiveEndpointStat(endpoint_id=EP, provider="tikhub", keys=9, snapshots=11,
                                  bodies_kept=11, kept_bytes=11))
        await s.commit()

    result = await archive_retention.run()

    assert (result["keys"], result["snapshots"], result["marks"]) == (2, 4, 2)
    assert result["pass_complete"] and result["stopped"] == "pass_complete"
    keys, snaps, marks = await _left()
    assert keys == {_h(n) for n in ("asked-lately", "young", "archive-recorded", "archive-now",
                                    "terminal", "paid-lately", "retry-row")}
    assert (snaps, marks) == (7, 1)
    async with session_maker() as s:
        stat = await s.get(ArchiveEndpointStat, EP)
        # 2 keys, 4 snapshots; 3 of them kept bytes (one is a dedup reference), 1+1+1 bytes
        assert (stat.keys, stat.snapshots, stat.bodies_kept, stat.kept_bytes) == (7, 7, 8, 8)
        # Every pointer a surviving key or snapshot holds still names a row.
        ids = set((await s.execute(select(ArchiveSnapshot.id))).scalars().all())
        pointers = set((await s.execute(select(ArchiveKey.result_snapshot_id))).scalars().all())
        carriers = set((await s.execute(select(ArchiveSnapshot.body_of)
                                        .where(ArchiveSnapshot.body_of.is_not(None)))).scalars().all())
        assert pointers - {None} <= ids and carriers <= ids
    # The team-facing read of a deleted question answers cleanly: no longer on file.
    assert await archive.resolve_result(_h("dormant"), _h("a")) is None
    assert await archive.resolve_result(_h("asked-lately"), _h("a")) is not None


async def test_a_paid_call_whose_recording_was_shed_keeps_its_older_answer_through_retention(
        clients: AsyncClient, serve, retention_on, monkeypatch):
    """Off the serving allowlist a paid call is not marked, but a recording the recorder sheds
    leaves the key's timestamps old; the mark is then what keeps the older identical answer the
    call's result points at."""
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", "some.other.endpoint")
    first = await clients.get(f"/call/{EP}?aweme_id=7")
    assert first.status_code == 200
    await archive.drain()
    old = utcnow_naive() - timedelta(days=40)
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        key.created_at = key.fetched_at = key.last_requested_at = old
        snap = (await s.execute(select(ArchiveSnapshot))).scalar_one()
        await s.commit()
        key_hash, content_hash = key.key_hash, snap.content_hash
        assert (await s.execute(select(ArchiveKeyOrg))).scalars().all() == []

    monkeypatch.setattr(archive, "_MAX_PENDING", 0)
    again = await clients.get(f"/call/{EP}?aweme_id=7")
    assert again.status_code == 200 and int(again.headers["X-Treg-Cost-Micro"]) > 0
    assert again.content == first.content

    await archive_retention.run()
    assert await archive.resolve_result(key_hash, content_hash) is not None


async def test_a_paid_call_whose_recording_failed_later_keeps_its_older_answer_through_retention(
        clients: AsyncClient, serve, retention_on, monkeypatch):
    """A recording admitted to the queue that then fails leaves no mark off the allowlist; it
    touches the key instead, so retention still sees the question asked."""
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", "some.other.endpoint")
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200
    await archive.drain()
    old = utcnow_naive() - timedelta(days=40)
    async with session_maker() as s:
        key = (await s.execute(select(ArchiveKey))).scalar_one()
        key.created_at = key.fetched_at = key.last_requested_at = old
        snap = (await s.execute(select(ArchiveSnapshot))).scalar_one()
        await s.commit()
        key_hash, content_hash = key.key_hash, snap.content_hash

    async def fails(**_):
        raise RuntimeError("database went away")
    monkeypatch.setattr(archive, "_store_locked", fails)
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200
    await archive.drain()
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKeyOrg))).scalars().all() == []

    await archive_retention.run()
    assert await archive.resolve_result(key_hash, content_hash) is not None


async def test_off_by_default_and_a_dry_run_counts_without_deleting(clients: AsyncClient, monkeypatch):
    await _key("dormant", age_days=40, bodies=(("a", "r2"), ("b", None)))
    await _mark("dormant")
    assert get_settings().archive_retention_enabled is False
    off = await archive_retention.run()
    assert off["stopped"] == "disabled" and off["keys"] == 0
    dry = await archive_retention.run(dry_run=True, pause_s=0)
    assert (dry["keys"], dry["snapshots"], dry["marks"], dry["objects"]) == (1, 2, 1, 1)
    assert (await _left())[0] == {_h("dormant")}
    async with session_maker() as s:
        assert await s.get(ArchiveRetentionCursor, archive_retention.CURSOR_ID) is None


async def test_orphaned_objects_go_after_the_grace_period_and_shared_ones_stay(
        clients: AsyncClient, retention_on, store):
    for body in ("only-here", "shared"):
        store.objects[_h(body)] = body.encode()
    await _key("dormant", age_days=40, bodies=(("only-here", "r2"), ("shared", "both")))
    await _key("kept", age_days=40, asked_days=1, bodies=(("shared", "r2"),))
    result = await archive_retention.run()
    assert (result["keys"], result["objects_pending"], result["objects"]) == (1, 1, 0)
    assert set(store.objects) == {_h("only-here"), _h("shared")}    # rows first, bytes later
    early = await archive_retention.run()                           # inside the grace period
    assert early["objects"] == 0 and _h("only-here") in store.objects
    later = await archive_retention.run(object_grace_s=0)
    assert later["objects"] == 1 and set(store.objects) == {_h("shared")}
    async with session_maker() as s:
        rows = (await s.execute(select(ArchiveObjectPending))).scalars().all()
    assert [(r.content_hash, r.deleting, r.deleted_at is not None) for r in rows] \
        == [(_h("only-here"), True, True)]                              # the tombstone


async def test_a_failed_or_impossible_object_delete_waits_for_the_next_run(
        clients: AsyncClient, retention_on, store):
    await _key("dormant", age_days=40, bodies=(("a", "r2"),))
    store.objects[_h("a")] = b"a"
    assert (await archive_retention.run())["keys"] == 1                 # rows go first

    real_delete = store.delete

    async def broken(_hash):
        raise RuntimeError("store down")
    store.delete = broken
    failed = await archive_retention.run(object_grace_s=0)
    assert failed["objects"] == 0 and _h("a") in store.objects

    bootstrap.configure_archive_object_store(None)
    missing = await archive_retention.run(object_grace_s=0)
    assert missing["stopped"] == "error" and "object store" in missing["error"]

    store.delete = real_delete
    bootstrap.configure_archive_object_store(store)
    assert (await archive_retention.run(object_grace_s=0))["objects"] == 1
    assert store.objects == {}


async def test_a_run_stops_at_its_time_budget_and_the_next_resumes(clients: AsyncClient, retention_on):
    ids = [await _key(f"dormant-{i}", age_days=40) for i in range(3)]
    ticks = iter([0, 0, 0, 0, 10, 10])     # start, object deletes, batch 1, batch 2, then over budget
    first = await archive_retention.run(batch=1, max_seconds=5, after=ids[0] - 1,
                                        clock=lambda: next(ticks))
    assert (first["keys"], first["stopped"], first["next_after"]) == (2, "time_budget", ids[1])
    async with session_maker() as s:
        assert (await s.get(ArchiveRetentionCursor, archive_retention.CURSOR_ID)).after_id == ids[1]
    second = await archive_retention.run(batch=1)
    assert (second["start_after"], second["keys"], second["pass_complete"]) == (ids[1], 1, True)
    async with session_maker() as s:
        cursor = await s.get(ArchiveRetentionCursor, archive_retention.CURSOR_ID)
        assert (cursor.after_id, cursor.passes) == (0, 1)


async def test_a_recording_whose_key_went_meanwhile_records_it_again(clients: AsyncClient, serve,
                                                                      monkeypatch):
    """The recorder reads the key unlocked, then locks it; retention may delete it in between."""
    from sqlalchemy.exc import NoResultFound

    url = "https://api.tikhub.io/x?aweme_id=9"
    await archive._store(method="GET", endpoint_id=EP, provider="tikhub", url=url, caller_body=b"",
                         headers={}, status_code=200, media_type="application/json", body=b'{"n":1}')
    real, calls = archive._lock_archive_key, []

    async def deleted_then_real(s, key_id):
        calls.append(key_id)
        if len(calls) == 1:
            async with session_maker() as other:
                from treg.domain.governance.teams import erase_archive_keys
                await erase_archive_keys(other, [key_id])
                await other.commit()
            raise NoResultFound()
        return await real(s, key_id)
    monkeypatch.setattr(archive, "_lock_archive_key", deleted_then_real)
    await archive._store(method="GET", endpoint_id=EP, provider="tikhub", url=url, caller_body=b"",
                         headers={}, status_code=200, media_type="application/json", body=b'{"n":2}')
    async with session_maker() as s:
        keys = (await s.execute(select(ArchiveKey))).scalars().all()
        snaps = (await s.execute(select(ArchiveSnapshot))).scalars().all()
    assert len(keys) == 1 and [x.version for x in snaps] == [1] and len(calls) == 1


async def test_the_worker_command(clients: AsyncClient, monkeypatch, capsys):
    await _key("dormant", age_days=40)
    args = argparse.Namespace(dry_run=True, days=None, batch_size=None, pause_seconds=0,
                              max_seconds=None, max_keys=None, after=None)
    assert await worker._archive_retain(args) == 0
    assert json.loads(capsys.readouterr().out)["keys"] == 1
    args.dry_run = False
    assert await worker._archive_retain(args) == 0
    assert json.loads(capsys.readouterr().out)["stopped"] == "disabled"
    monkeypatch.setattr(get_settings(), "archive_retention_enabled", True)
    assert await worker._archive_retain(args) == 0
    assert json.loads(capsys.readouterr().out)["keys"] == 1
    assert (await _left())[0] == set()


async def test_every_statement_is_capped_on_postgres(clients: AsyncClient, retention_on):
    from sqlalchemy import event
    await _key("dormant", age_days=40)
    engine = session_maker.kw["bind"].sync_engine
    seen: list[str] = []

    def record(conn, cursor, statement, *args):
        seen.append(statement)
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert (await archive_retention.run())["keys"] == 1
    finally:
        event.remove(engine, "before_cursor_execute", record)
    caps = [s for s in seen if s.startswith("SET LOCAL statement_timeout")]
    if engine.dialect.name != "postgresql":
        assert caps == []
        return
    deletes = [s for s in seen if s.lstrip().upper().startswith("DELETE")]
    assert deletes and len(caps) >= 3
    assert not any("NOT IN (SELECT" in s.upper() for s in seen)


def test_a_batch_too_large_to_bind_is_refused_up_front():
    with pytest.raises(ValueError, match="batch 1..10000"):
        asyncio.run(archive_retention.run(dry_run=True, batch=archive_retention.MAX_BATCH + 1))


async def test_a_payment_on_a_mark_being_deleted_does_not_wait_behind_the_job(
        clients: AsyncClient, retention_on, monkeypatch):
    """The job's slow deletes run before it touches any mark, so a settle upserting a mark (under
    its team's org row lock) never queues behind them; a mark paid for meanwhile stays."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    await _key("dormant", age_days=40)
    await _mark("dormant", org_id=1)
    real_erase_keys = archive_retention.erase_archive_keys
    waited: list[float] = []

    async def pay_while_the_job_deletes(db, key_ids, **options):
        gone = await real_erase_keys(db, key_ids, **options)     # the slow statements, still uncommitted
        started = time.monotonic()
        async with session_maker() as payment:
            await payment.execute(text("SET LOCAL lock_timeout = '2s'"))
            await archive.note_org_use_in_transaction(payment, 1, _h("dormant"))
            await payment.commit()
        waited.append(time.monotonic() - started)
        return gone
    monkeypatch.setattr(archive_retention, "erase_archive_keys", pay_while_the_job_deletes)

    result = await asyncio.wait_for(archive_retention.run(), timeout=10)

    assert waited and waited[0] < 1.0
    assert (result["keys"], result["marks"]) == (1, 0)
    async with session_maker() as s:
        mark = (await s.execute(select(ArchiveKeyOrg))).scalar_one()
        assert mark.calls == 2 and mark.last_call_at > utcnow_naive() - timedelta(minutes=1)


async def test_the_live_retry_check_reads_the_partial_index(clients: AsyncClient):
    """Both reads of a batch ask per candidate whether a live retry row replays from it; on
    PostgreSQL that is an index probe, not a scan of the whole idempotentcall table."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("the plan is PostgreSQL's")
    now = utcnow_naive()
    query = (select(ArchiveKey.id).where(ArchiveKey.id > 0, ArchiveKey.id <= 5000,
                                         *archive_retention.dormant(now - timedelta(days=30), now)))
    async with session_maker() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        compiled = query.compile(s.get_bind(), compile_kwargs={"literal_binds": True})
        plan = "\n".join((await s.execute(text(f"EXPLAIN {compiled}"))).scalars().all())
    # The planner may probe the new index per candidate or hash the live trimmed rows read
    # through the other partial index; either way it never reads the whole table.
    assert "ix_idempotentcall_archive_key_hash" in plan or "ix_idempotentcall_archive_live" in plan
    assert "Seq Scan on idempotentcall" not in plan
    async with session_maker() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        probe = "\n".join((await s.execute(text(
            "EXPLAIN SELECT 1 FROM idempotentcall WHERE archive_key_hash = 'k' "
            "AND archive_content_hash IS NOT NULL"))).scalars().all())
    assert "ix_idempotentcall_archive_key_hash" in probe


def _revision(prefix: str):
    path = next(files("treg").joinpath("alembic", "versions").glob(f"{prefix}_*.py"))
    spec = importlib.util.spec_from_file_location(f"revision_{prefix}_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run_revision(module) -> None:
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            module.upgrade()
    async with session_maker.kw["bind"].connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def test_a_large_idempotentcall_is_refused_and_the_manual_build_finishes_it(clients: AsyncClient):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("the concurrent build is PostgreSQL's")
    module = _revision("0123")
    async with session_maker() as s:
        await s.execute(text(f"DROP INDEX IF EXISTS {module.NAME}"))
        for i in range(3):
            s.add(IdempotentCall(org_id=1, membership_id=1, key=f"k{i}", status="done",
                                 expires_at=utcnow_naive() + timedelta(hours=1)))
        await s.commit()
    module.BUILD_IN_MIGRATION_MAX_ROWS = 2

    with pytest.raises(RuntimeError, match="CREATE INDEX CONCURRENTLY") as refused:
        await _run_revision(module)
    validity = text("SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                    "WHERE c.relname = :name")
    async with session_maker() as s:
        assert (await s.execute(validity, {"name": module.NAME})).scalar() is None

    statements = [line.strip().rstrip(";") for line in str(refused.value).splitlines()[1:]
                  if line.strip() and not line.strip().startswith("SELECT")]
    async with session_maker.kw["bind"].connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        for statement in statements:
            await connection.execute(text(statement))
    await _run_revision(module)        # a valid index: nothing to build, no refusal
    async with session_maker() as s:
        assert (await s.execute(validity, {"name": module.NAME})).scalar() is True


async def test_a_run_stops_after_max_keys_and_the_next_resumes(clients: AsyncClient, retention_on):
    for i in range(3):
        await _key(f"dormant-{i}", age_days=40)
    first = await archive_retention.run(batch=1, max_keys=2, after=0)
    assert (first["keys"], first["stopped"]) == (2, "max_keys")
    second = await archive_retention.run(batch=1, max_keys=2)
    assert (second["keys"], second["pass_complete"]) == (1, True)
    assert (await _left())[0] == set()


async def test_a_dry_run_reads_through_the_read_session_maker(clients: AsyncClient, monkeypatch, capsys):
    import treg.infra.db as infra_db

    opened = []

    def replica():
        opened.append(1)
        return session_maker()
    monkeypatch.setattr(infra_db, "read_session_maker", replica)
    await _key("dormant", age_days=40)
    args = argparse.Namespace(dry_run=True, days=None, batch_size=None, pause_seconds=0,
                              max_seconds=None, max_keys=None, after=None)
    assert await worker._archive_retain(args) == 0
    assert json.loads(capsys.readouterr().out)["keys"] == 1
    assert opened


async def test_a_second_run_while_one_works_answers_busy(clients: AsyncClient, retention_on):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("advisory locks are PostgreSQL's")
    await _key("dormant", age_days=40)
    async with session_maker.kw["bind"].connect() as other:
        assert (await other.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                    {"k": archive_retention.RUN_LOCK_KEY})).scalar_one()
        busy = await archive_retention.run()
        assert (busy["stopped"], busy["keys"]) == ("busy", 0)
        await other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": archive_retention.RUN_LOCK_KEY})
    assert (await archive_retention.run())["keys"] == 1


async def test_a_mark_a_settle_holds_is_skipped_not_waited_for(clients: AsyncClient, retention_on):
    """A settle that already upserted a mark (holding its row lock, uncommitted) must not make
    the job's mark delete wait: the job skips that mark and still deletes the key."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    await _key("dormant", age_days=40)
    await _mark("dormant", org_id=1)
    await _mark("dormant", org_id=2)
    async with session_maker() as settle:
        await archive.note_org_use_in_transaction(settle, 1, _h("dormant"))   # holds the row lock
        result = await asyncio.wait_for(archive_retention.run(), timeout=10)
        await settle.commit()
    assert (result["keys"], result["marks"], result["skipped_batches"]) == (1, 1, 0)
    async with session_maker() as s:
        marks = (await s.execute(select(ArchiveKeyOrg))).scalars().all()
    assert [(m.org_id, m.calls) for m in marks] == [(1, 2)]


async def test_a_rolled_back_batch_deletes_no_object(clients: AsyncClient, retention_on, store,
                                                     monkeypatch):
    """The reviewer's lock-timeout case: another key records X after the candidate read and a
    session holds the running-total row the batch needs, so the batch rolls back. Nothing in object storage was
    touched before the rows committed, so X stays and every snapshot naming it stays honest."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    store.objects[_h("x")] = b"x"
    await _key("dormant-a", age_days=40, bodies=(("x", "r2"),))
    async with session_maker() as s:
        s.add(ArchiveEndpointStat(endpoint_id=EP))
        await s.commit()
    real_erase, held = archive_retention.erase_archive_keys, {}

    async def record_lock_then_erase(db, key_ids, **options):
        await _key("young-b", age_days=0.01, bodies=(("x", "r2"),))
        lock = session_maker()
        await lock.__aenter__()
        await lock.execute(select(ArchiveEndpointStat).where(ArchiveEndpointStat.endpoint_id == EP)
                           .with_for_update())
        held["lock"] = lock
        return await real_erase(db, key_ids, **options)
    monkeypatch.setattr(archive_retention, "erase_archive_keys", record_lock_then_erase)
    first = await archive_retention.run(object_grace_s=0)
    await held["lock"].rollback()
    await held["lock"].__aexit__(None, None, None)
    monkeypatch.setattr(archive_retention, "erase_archive_keys", real_erase)
    second = await archive_retention.run(object_grace_s=0)
    third = await archive_retention.run(object_grace_s=0)

    assert first["skipped_batches"] == 1 and second["keys"] == 1
    assert first["objects"] == second["objects"] == third["objects"] == 0
    async with session_maker() as s:
        on_file = await archive.bytes_on_file(s, {(_h("young-b"), _h("x"))})
    assert _h("x") in store.objects and set(on_file) == {(_h("young-b"), _h("x"))}


async def test_a_recorder_that_saw_the_object_and_commits_later_keeps_its_bytes(
        clients: AsyncClient, retention_on, store, monkeypatch):
    """The reviewer's recorder case: a recorder found X in object storage (so it skipped the
    upload) and commits its snapshot only after the batch committed. The batch records X as
    pending; the object is deleted only after the grace period and only if still unreferenced,
    re-checked right before the delete, so X stays."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("concurrent sessions are PostgreSQL's")
    store.objects[_h("x")] = b"x"
    await _key("dormant-a", age_days=40, bodies=(("x", "r2"),))
    real_erase, held = archive_retention.erase_archive_keys, {}

    async def recorder_in_flight_then_erase(db, key_ids, **options):
        rec = session_maker()
        await rec.__aenter__()
        key = ArchiveKey(key_hash=_h("young-b"), endpoint_id=EP, provider="tikhub",
                         policy="transient", req_method="GET", req_url="https://x/y?q=b")
        rec.add(key)
        await rec.flush()
        rec.add(ArchiveSnapshot(key_id=key.id, version=1, content_hash=_h("x"), size_bytes=1,
                                body_storage="r2"))
        await rec.flush()                      # uncommitted: the batch cannot see it
        held["rec"] = rec
        return await real_erase(db, key_ids, **options)
    monkeypatch.setattr(archive_retention, "erase_archive_keys", recorder_in_flight_then_erase)

    result = await archive_retention.run()
    assert (result["keys"], result["objects_pending"], result["objects"]) == (1, 1, 0)
    await held["rec"].commit()
    await held["rec"].__aexit__(None, None, None)
    monkeypatch.setattr(archive_retention, "erase_archive_keys", real_erase)
    later = await archive_retention.run(object_grace_s=0)

    assert (later["objects"], later["objects_kept"]) == (0, 1)
    async with session_maker() as s:
        on_file = await archive.bytes_on_file(s, {(_h("young-b"), _h("x"))})
        assert (await s.execute(select(ArchiveObjectPending))).scalars().all() == []
    assert _h("x") in store.objects and set(on_file) == {(_h("young-b"), _h("x"))}


async def _run_while_erasing(erased_id: int) -> dict:
    """A retention run in which an erasure of `erased_id` deletes the key's snapshots and waits for
    the key, right after retention locked it. Both have committed on return."""
    from contextlib import asynccontextmanager

    from sqlalchemy.dialects import postgresql

    erasing_pid, erasures = asyncio.get_running_loop().create_future(), []

    async def erase():
        async with session_maker() as db:
            erasing_pid.set_result((await db.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            erased = await archive_retention.erase_archive_keys(db, [erased_id])
            await db.commit()
            return erased

    @asynccontextmanager
    async def erase_meanwhile():
        async with session_maker() as db:
            execute = db.execute

            async def watched(statement, *args, **kwargs):
                result = await execute(statement, *args, **kwargs)
                if not erasures and "FOR UPDATE OF archivekey" in str(
                        statement.compile(dialect=postgresql.dialect())):
                    pid = (await execute(text("SELECT pg_backend_pid()"))).scalar_one()
                    erasures.append(asyncio.create_task(erase()))
                    async with asyncio.timeout(5):        # until it waits for the key held here
                        waiting = {"pid": await erasing_pid}
                        while pid not in (await execute(
                                text("SELECT pg_blocking_pids(:pid)"), waiting)).scalar_one():
                            await asyncio.sleep(0.02)
                return result
            db.execute = watched
            yield db

    result = await archive_retention.run(session_factory=erase_meanwhile)
    assert await erasures[0] == 1
    return result


async def test_retention_leaves_a_key_to_the_erasure_that_holds_its_snapshots(
        clients: AsyncClient, retention_on):
    """Retention leaves that key alone and takes the rest of the batch, so neither is aborted."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    erased_id = await _key("being-erased", age_days=40)
    await _key("dormant", age_days=40, bodies=(("b", None),))
    result = await _run_while_erasing(erased_id)
    assert (result["keys"], result["snapshots"], result["skipped_batches"]) == (1, 1, 0)
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveKey.id))).all() == []


@pytest.mark.parametrize("in_use", [False, True])
@pytest.mark.parametrize("erasure_holds", ["snapshots", "key"])
async def test_an_object_shared_with_a_key_being_erased_is_not_orphaned(
        clients: AsyncClient, retention_on, store, erasure_holds, in_use):
    """The erasure leaves the shared object to the dormant key, and retention deletes that key
    while the erasure's own delete is uncommitted: the object is recorded, then deleted, unless a
    third key still uses it."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    store.objects[_h("x")] = b"x"
    erased_id = await _key("being-erased", age_days=40, bodies=(("x", "r2"),))
    await _key("dormant", age_days=40, bodies=(("x", "r2"),))
    if in_use:
        await _key("young", age_days=1, bodies=(("x", "r2"),))
    if erasure_holds == "snapshots":
        first = await _run_while_erasing(erased_id)
    else:
        async with session_maker() as erasure:
            await archive_retention.erase_archive_keys(erasure, [erased_id])
            first = await archive_retention.run()
            await erasure.commit()
    assert first["keys"] == 1 and _h("x") in store.objects
    await archive_retention.run(object_grace_s=0)
    assert (_h("x") in store.objects) == in_use and await _pending_hashes() == set()


@pytest.mark.parametrize("in_use", [False, True])
@pytest.mark.parametrize("other_storage", ["r2", "db"])
async def test_an_erasure_records_the_object_it_left_to_another_key(
        clients: AsyncClient, retention_on, store, other_storage, in_use):
    """The erasure kept X because another key had the same answer; retention deletes that key before
    the erasure's rows go. `db`: the other key never needed the object, so its delete tells nothing."""
    store.objects[_h("x")] = b"x"
    erased_id = await _key("being-erased", age_days=1, bodies=(("x", "both"),))
    await _key("dormant", age_days=40, bodies=(("x", other_storage),))
    if in_use:
        await _key("young", age_days=1, bodies=(("x", "r2"),))
    async with session_maker() as s:
        assert await teams.archive_bodies_only_under(s, [erased_id]) == set()
    assert (await archive_retention.run())["keys"] == 1
    async with session_maker() as s:
        erased = teams.ErasedArchive()
        await teams.erase_archive_keys(s, [erased_id], erased=erased)
        await teams.finish_archive_erasure(s, erased)
        await s.commit()
    assert await _pending_hashes() == {_h("x")}
    await archive_retention.run(object_grace_s=0)
    assert (_h("x") in store.objects) == in_use and await _pending_hashes() == set()


async def test_an_object_recorded_again_during_its_check_stays_recorded(
        clients: AsyncClient, retention_on, store, monkeypatch):
    """The check still sees a snapshot an erasure is deleting. The erasure records the object again
    and commits before the check drops its row: the row must stay, or nothing deletes the object."""
    store.objects[_h("x")] = b"x"
    erased_id = await _key("being-erased", age_days=1, bodies=(("x", "both"),))
    async with session_maker() as s:
        s.add(ArchiveObjectPending(content_hash=_h("x"), recorded_at=utcnow_naive() - timedelta(days=1)))
        await s.commit()
    real = archive_objects.drop

    async def erased_meanwhile(db, content_hash, **kw):
        await db.rollback()              # SQLite: end the read so the erasure can write
        async with session_maker() as s:
            erased = teams.ErasedArchive()
            await teams.erase_archive_keys(s, [erased_id], erased=erased)
            await teams.finish_archive_erasure(s, erased)
            await s.commit()
        return await real(db, content_hash, **kw)
    monkeypatch.setattr(archive_objects, "drop", erased_meanwhile)
    assert (await archive_retention.run())["objects_kept"] == 0
    assert await _pending_hashes() == {_h("x")} and _h("x") in store.objects
    await archive_retention.run(object_grace_s=0)
    assert _h("x") not in store.objects


async def _pending_hashes() -> set[str]:
    async with session_maker() as s:
        return set((await s.execute(select(ArchiveObjectPending.content_hash)
                                    .where(ArchiveObjectPending.deleted_at.is_(None)))).scalars().all())


async def test_a_recorder_that_confirmed_the_object_before_the_delete_keeps_the_bytes(
        clients: AsyncClient, serve, retention_on, store, monkeypatch):
    """A recorder confirms the object (so it skips the upload) after the batch committed, the due
    delete then takes the object, and the recorder commits last. It sees the `deleting` mark (the
    tombstone stays one grace period) and keeps the bytes in its row: the answer stays readable."""
    body = b'{"n":1}'
    ch = archive.content_hash(body)
    store.objects[ch] = body
    await _key("dormant-a", age_days=40, bodies=((body.decode(), "r2"),))
    assert (await archive_retention.run())["objects_pending"] == 1
    real_prepare = archive_bodies.prepare

    async def confirmed_then_deleted(*args, **kwargs):
        plan = await real_prepare(*args, **kwargs)        # the object is there: no upload
        assert plan.storage == "r2"
        later = await archive_retention.run(object_grace_s=0)
        assert later["objects"] == 1 and ch not in store.objects
        return plan
    monkeypatch.setattr(archive_bodies, "prepare", confirmed_then_deleted)
    await archive._store(method="GET", endpoint_id=EP, provider="tikhub",
                         url="https://api.tikhub.io/x?aweme_id=late", caller_body=b"", headers={},
                         status_code=200, media_type="application/json", body=body,
                         plan=archive_bodies.WritePlan("r2"))
    async with session_maker() as s:
        late = (await s.execute(select(ArchiveKey).where(ArchiveKey.key_hash != _h("dormant-a")))).scalar_one()
        snap = (await s.execute(select(ArchiveSnapshot).where(ArchiveSnapshot.key_id == late.id))).scalar_one()
    assert snap.body_storage == "db"
    assert await archive.answer_bytes(late.key_hash, ch) == body


@pytest.mark.parametrize("uploaded", ["after the tombstone", "before the tombstone"])
async def test_an_object_uploaded_after_its_delete_is_deleted_again(
        clients: AsyncClient, serve, retention_on, store, monkeypatch, uploaded):
    """A recorder uploads X again and then sees the `deleting` mark: its snapshot keeps the bytes and
    does not name the object, so nothing but a new record of X can get the upload deleted."""
    body = b'{"n":1}'
    ch = archive.content_hash(body)
    monkeypatch.setattr(get_settings(), "archive_body_write", "r2")
    store.objects[ch] = body
    async with session_maker() as s:
        s.add(ArchiveObjectPending(content_hash=ch, recorded_at=utcnow_naive() - timedelta(hours=1)))
        await s.commit()

    async def checked_before_the_delete(_hash):
        return None
    monkeypatch.setattr(archive, "_object_being_deleted", checked_before_the_delete)

    async def recorded_again():
        await archive._store(method="GET", endpoint_id=EP, provider="tikhub",
                             url="https://api.tikhub.io/x?aweme_id=again", caller_body=b"", headers={},
                             status_code=200, media_type="application/json", body=body,
                             plan=archive_bodies.WritePlan("r2"))
    real_delete = store.delete

    async def delete_then_recorded(content_hash):
        await real_delete(content_hash)
        await recorded_again()
    if uploaded == "before the tombstone":
        monkeypatch.setattr(store, "delete", delete_then_recorded)
    await archive_retention.run(object_grace_s=0)
    monkeypatch.setattr(store, "delete", real_delete)
    if uploaded == "after the tombstone":
        assert ch not in store.objects
        await recorded_again()
    async with session_maker() as s:
        assert (await s.execute(select(ArchiveSnapshot.body_storage))).scalars().all() == ["db"]
    assert ch in store.objects and await _pending_hashes() == {ch}
    await archive_retention.run(object_grace_s=0)
    assert ch not in store.objects and await _pending_hashes() == set()


async def test_a_body_recorded_often_does_not_postpone_its_pending_delete(clients: AsyncClient):
    due = utcnow_naive() - timedelta(hours=1)
    async with session_maker() as s:
        s.add_all([ArchiveObjectPending(content_hash=_h("pending"), recorded_at=due, deleting=True),
                   ArchiveObjectPending(content_hash=_h("gone"), recorded_at=due, deleting=True, deleted_at=due),
                   ArchiveObjectPending(content_hash=_h("unmarked"), recorded_at=due)])
        await s.commit()
        for _ in range(2):
            assert [await archive._object_may_be_gone(s, _h(b)) for b in ("pending", "gone", "unmarked", "none")] \
                == [True, True, False, False]
        await s.commit()
        rows = {r.content_hash: r for r in (await s.execute(select(ArchiveObjectPending))).scalars()}
    assert rows[_h("pending")].recorded_at == rows[_h("unmarked")].recorded_at == due
    assert rows[_h("gone")].deleted_at is None and rows[_h("gone")].recorded_at > due


async def test_a_body_recorded_often_goes_back_to_object_storage(clients: AsyncClient, serve, retention_on,
                                                                store, monkeypatch):
    """While the mark stands nothing is uploaded, so it expires although the body keeps coming."""
    body = b'{"n":1}'
    ch = archive.content_hash(body)
    monkeypatch.setattr(get_settings(), "archive_body_write", "r2")
    gone = utcnow_naive()
    async with session_maker() as s:
        s.add(ArchiveObjectPending(content_hash=ch, recorded_at=gone, deleting=True, deleted_at=gone))
        await s.commit()

    async def recorded(n):
        await archive._store(method="GET", endpoint_id=EP, provider="tikhub",
                             url=f"https://api.tikhub.io/x?aweme_id={n}", caller_body=b"", headers={},
                             status_code=200, media_type="application/json", body=body,
                             plan=archive_bodies.WritePlan("r2"))
        async with session_maker() as s:
            return (await s.execute(select(ArchiveSnapshot.body_storage)
                                    .order_by(ArchiveSnapshot.id.desc()).limit(1))).scalar_one()
    assert [await recorded(n) for n in range(3)] == ["db"] * 3
    assert store.put_calls == 0
    async with session_maker() as s:
        row = (await s.execute(select(ArchiveObjectPending))).scalar_one()
        assert row.deleted_at == gone                # the tombstone was not reopened
        await archive_objects.forget_deleted(s, before=utcnow_naive() + timedelta(seconds=1))
        await s.commit()
    assert await recorded(3) == "r2" and ch in store.objects


async def test_a_slow_look_for_the_mark_gives_its_slot_back(clients: AsyncClient, monkeypatch):
    async def stuck(_db, _hash):
        await asyncio.Event().wait()
    monkeypatch.setattr(archive_objects, "is_deleting", stuck)
    monkeypatch.setattr(archive, "_DELETING_CHECK_S", 0.05)
    assert await asyncio.wait_for(archive._object_being_deleted(_h("x")), 5) is None
    assert archive._get_sem()._value == archive._MAX_CONCURRENT_WRITES


async def test_two_recorders_that_waited_for_the_mark_do_not_deadlock(clients: AsyncClient):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    due = utcnow_naive() - timedelta(hours=1)
    async with session_maker() as s:
        s.add(ArchiveObjectPending(content_hash=_h("x"), recorded_at=due))
        await s.commit()

    async def recorder():
        async with session_maker() as s:
            seen = await archive._object_may_be_gone(s, _h("x"))
            await asyncio.sleep(0.1)
            await s.commit()
            return seen
    async with session_maker() as retention:
        assert await archive_objects.mark_deleting(retention, _h("x"), due_before=utcnow_naive())
        recorders = [asyncio.create_task(recorder()) for _ in range(2)]
        await asyncio.sleep(0.5)                 # both wait for the mark
        await retention.commit()
    assert await asyncio.wait_for(asyncio.gather(*recorders), 10) == [True, True]


async def test_more_than_a_page_of_due_objects_all_go_in_one_run(clients: AsyncClient, retention_on, store):
    now = utcnow_naive()
    for i in range(1200):
        store.objects[_h(f"b{i}")] = b"."
    async with session_maker() as s:
        s.add_all([ArchiveObjectPending(content_hash=_h(f"b{i}"), recorded_at=now - timedelta(hours=1))
                   for i in range(1200)])
        await s.commit()
    result = await archive_retention.run(object_grace_s=0, max_seconds=3600)
    assert result["objects"] == 1200 and store.objects == {} and await _pending_hashes() == set()


async def test_failing_objects_move_back_and_do_not_block_the_rest(clients: AsyncClient, retention_on,
                                                                   store):
    now = utcnow_naive()
    for i in range(3):
        store.objects[_h(f"b{i}")] = b"."
    async with session_maker() as s:
        s.add_all([ArchiveObjectPending(content_hash=_h(f"b{i}"), recorded_at=now - timedelta(hours=3 - i))
                   for i in range(3)])
        await s.commit()
    real = store.delete

    async def fail_two_oldest(content_hash):
        if content_hash in (_h("b0"), _h("b1")):
            raise RuntimeError("permanent 403")
        return await real(content_hash)
    store.delete = fail_two_oldest
    result = archive_retention.RetentionResult(enabled=True, dry_run=False)
    await archive_retention._delete_due_objects(result, grace_s=60, session_factory=session_maker,
                                                spent=lambda: False, page=2)
    assert (result.objects, result.objects_failed) == (1, 2)
    assert _h("b2") not in store.objects
    async with session_maker() as s:
        rows = {r.content_hash: r for r in (await s.execute(select(ArchiveObjectPending))).scalars().all()}
    assert {rows[_h("b0")].attempts, rows[_h("b1")].attempts} == {1}
    assert rows[_h("b0")].recorded_at > now - timedelta(minutes=1)      # back of the queue
    assert rows[_h("b2")].deleted_at is not None                         # the tombstone


async def test_a_trim_racing_retention_never_leaves_a_paid_replay_without_its_answer(
        clients: AsyncClient, platform_on, retention_on, store, monkeypatch):
    """Trim checks the answer is on file, retention deletes that key, trim would then clear the
    row's own copy: the key lock and the re-check in the trim's UPDATE keep the copy."""
    from treg.application.call import idempotency
    from treg.models import CallRecord
    from tests.test_marketplace_call import _seed_answer

    body = b'{"rows":[1]}'
    row_id = await _seed_answer(clients, "idem-1", body=body)
    await _key("k1", age_days=40, bodies=((body.decode(), "db"),))
    async with session_maker() as s:
        row = await s.get(IdempotentCall, row_id)
        row.call_ref = "call-1"
        row.created_at = utcnow_naive() - timedelta(hours=1)
        s.add(CallRecord(org_id=row.org_id, user_email="t@x.dev", tool_name="t", call_ref="call-1",
                         endpoint_id=EP, method="GET", path="/x", status_code=200,
                         archive_key_hash=_h("k1"), archive_content_hash=archive.content_hash(body)))
        await s.commit()
    real = archive.bytes_on_file

    async def on_file_then_retention(db_, pairs):
        found = await real(db_, pairs)
        assert (await archive_retention.run())["keys"] == 1      # another worker, in between
        return found
    monkeypatch.setattr(archive, "bytes_on_file", on_file_then_retention)
    trimmed = await idempotency.trim_archived_answers(pause_s=0)
    async with session_maker() as s:
        row = await s.get(IdempotentCall, row_id)
    assert trimmed.trimmed == 0 and row.response_body == body and row.archive_content_hash is None


async def test_the_trim_holds_keys_only_for_its_updates(clients: AsyncClient, platform_on, monkeypatch):
    """The trim reads and hashes the bodies first and locks the keys only for the updates, so a
    recorder (which locks its key) never waits behind a slow page."""
    from treg.application.call import idempotency
    from treg.models import CallRecord
    from tests.test_marketplace_call import _seed_answer

    body = b'{"rows":[2]}'
    row_id = await _seed_answer(clients, "idem-2", body=body)
    await _key("k2", age_days=1, bodies=((body.decode(), "db"),))
    async with session_maker() as s:
        row = await s.get(IdempotentCall, row_id)
        row.call_ref = "call-2"
        row.created_at = utcnow_naive() - timedelta(hours=1)
        s.add(CallRecord(org_id=row.org_id, user_email="t@x.dev", tool_name="t", call_ref="call-2",
                         endpoint_id=EP, method="GET", path="/x", status_code=200,
                         archive_key_hash=_h("k2"), archive_content_hash=archive.content_hash(body)))
        await s.commit()
    real_hash, real_lock, steps = archive.content_hash, archive.lock_keys_for_share, []

    def hash_(raw):
        steps.append("hash")
        return real_hash(raw)

    async def lock(db_, hashes):
        steps.append("lock")
        return await real_lock(db_, hashes)
    monkeypatch.setattr(archive, "content_hash", hash_)
    monkeypatch.setattr(archive, "lock_keys_for_share", lock)
    trimmed = await idempotency.trim_archived_answers(pause_s=0)
    assert trimmed.trimmed == 1
    first_lock = steps.index("lock")
    assert "hash" in steps[:first_lock] and "hash" not in steps[first_lock:]


async def test_the_trim_finds_archive_answers_on_the_read_session(clients: AsyncClient, platform_on,
                                                                  monkeypatch):
    """The call's archive link and whether its bytes are on file are read on the read session (the
    replica when configured); the update re-checks both on the primary."""
    from contextlib import asynccontextmanager

    from treg.application.call import idempotency
    from treg.models import CallRecord
    from tests.test_marketplace_call import _seed_answer

    body = b'{"rows":[3]}'
    row_id = await _seed_answer(clients, "idem-3", body=body)
    await _key("k3", age_days=1, bodies=((body.decode(), "db"),))
    async with session_maker() as s:
        row = await s.get(IdempotentCall, row_id)
        row.call_ref = "call-3"
        row.created_at = utcnow_naive() - timedelta(hours=1)
        s.add(CallRecord(org_id=row.org_id, user_email="t@x.dev", tool_name="t", call_ref="call-3",
                         endpoint_id=EP, method="GET", path="/x", status_code=200,
                         archive_key_hash=_h("k3"), archive_content_hash=archive.content_hash(body)))
        await s.commit()
    read_sessions, on_file_reads = [], []

    @asynccontextmanager
    async def read_session():
        async with session_maker() as db_:
            read_sessions.append(db_)
            yield db_
    real = archive.bytes_on_file

    async def on_file(db_, pairs):
        on_file_reads.append(db_)
        return await real(db_, pairs)
    monkeypatch.setattr(archive, "bytes_on_file", on_file)
    trimmed = await idempotency.trim_archived_answers(pause_s=0, make_read_session=read_session)
    assert trimmed.trimmed == 1
    assert on_file_reads and all(any(db_ is r for r in read_sessions) for db_ in on_file_reads)


async def test_with_no_replica_the_trim_reads_on_its_page_session(clients: AsyncClient, platform_on):
    """No replica configured: the read session is the primary's pool, so the trim reads the links
    on the page's own session and a one-connection pool never waits on itself."""
    from contextlib import asynccontextmanager

    from treg.application.call import idempotency
    from treg.models import CallRecord
    from tests.test_marketplace_call import _seed_answer

    body = b'{"rows":[4]}'
    row_id = await _seed_answer(clients, "idem-4", body=body)
    await _key("k4", age_days=1, bodies=((body.decode(), "db"),))
    async with session_maker() as s:
        row = await s.get(IdempotentCall, row_id)
        row.call_ref = "call-4"
        row.created_at = utcnow_naive() - timedelta(hours=1)
        s.add(CallRecord(org_id=row.org_id, user_email="t@x.dev", tool_name="t", call_ref="call-4",
                         endpoint_id=EP, method="GET", path="/x", status_code=200,
                         archive_key_hash=_h("k4"), archive_content_hash=archive.content_hash(body)))
        await s.commit()
    open_now, most = 0, 0

    @asynccontextmanager
    async def one_pool():
        nonlocal open_now, most
        open_now += 1
        most = max(most, open_now)
        try:
            async with session_maker() as db_:
                yield db_
        finally:
            open_now -= 1
    trimmed = await idempotency.trim_archived_answers(pause_s=0, make_session=one_pool,
                                                      make_read_session=one_pool)
    assert trimmed.trimmed == 1 and most == 1


async def test_a_held_pending_row_never_stops_the_run(clients: AsyncClient, retention_on, store):
    """Another session holds one pending row: marking it times out, and so does moving it back.
    The run logs it and deletes the other objects."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    now = utcnow_naive()
    for name in ("held", "free"):
        store.objects[_h(name)] = b"."
    async with session_maker() as s:
        s.add_all([ArchiveObjectPending(content_hash=_h(name), recorded_at=now - timedelta(hours=1))
                   for name in ("held", "free")])
        await s.commit()
    async with session_maker() as holder:
        await holder.execute(text("SELECT 1 FROM archiveobjectpending WHERE content_hash = :h FOR UPDATE"),
                             {"h": _h("held")})
        result = await archive_retention.run(object_grace_s=0)
        await holder.rollback()
    assert result["stopped"] == "pass_complete" and result["objects"] == 1
    assert result["objects_failed"] == 1
    assert _h("held") in store.objects and _h("free") not in store.objects


async def test_a_grace_period_shorter_than_a_recording_is_refused(clients: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_retention_enabled", True)
    with pytest.raises(ValueError, match="grace period must be at least"):
        await archive_retention.run(object_grace_s=archive_retention.MIN_OBJECT_GRACE_S - 1)
    assert (await archive_retention.run(dry_run=True, object_grace_s=0))["dry_run"] is True
