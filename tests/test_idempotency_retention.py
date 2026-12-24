"""Global retention without breaking live paid-response replay."""
from contextlib import asynccontextmanager

import pytest
from asyncpg.exceptions import (
    ConnectionDoesNotExistError, ConnectionRejectionError, InterfaceError, ProtocolViolationError, SerializationError,
)
from sqlalchemy import delete, event, func, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlmodel import select

from treg.application.call import idempotency
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import IdempotentCall
from test_marketplace_call import EP, _balance, _seed_answer, platform_on  # noqa: F401


async def test_cleanup_preserves_live_replay_and_pending_claims(clients, platform_on):
    for n in range(5):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)
    await _seed_answer(clients, "valid", body=b'{"saved":true}')
    await _seed_answer(clients, "pending", status="pending")
    await _seed_answer(clients, "expired-pending", status="pending", ttl_s=-3600)
    dry = await idempotency.prune_expired_idempotency(dry_run=True)
    assert dry.eligible == 5 and dry.deleted == 0
    result = await idempotency.prune_expired_idempotency(batch_size=2, pause_s=0)
    assert (result.deleted, result.batches, result.complete) == (5, 4, True)
    async with session_maker() as db:
        assert set((await db.scalars(select(IdempotentCall.key))).all()) == {
            "valid", "pending", "expired-pending"}
    before = await _balance(clients)
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "valid"})
    assert replay.status_code == 200 and replay.json() == {"saved": True}
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true"
    assert await _balance(clients) == before
    pending = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "pending"})
    assert pending.status_code == 409
    assert (await idempotency.prune_expired_idempotency(pause_s=0)).deleted == 0


async def test_bounded_sweep_resumes_next_run(clients):
    for n in range(5):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)
    result = await idempotency.prune_expired_idempotency(batch_size=2, max_batches=1, pause_s=0)
    assert (result.deleted, result.complete) == (2, False)
    result = await idempotency.prune_expired_idempotency(batch_size=2, pause_s=0)
    assert (result.deleted, result.complete) == (3, True)


async def test_concurrent_cleanup_and_new_rows_do_not_extend_sweep(clients, monkeypatch):
    ids = [await _seed_answer(clients, f"old-{n}", ttl_s=-3600) for n in range(4)]
    original_sleep = idempotency.asyncio.sleep
    first = True

    async def interleave(seconds):
        nonlocal first
        if first:
            first = False
            # Simulate the existing caller-scoped cleanup between committed batches.
            async with session_maker() as db:
                await db.execute(delete(IdempotentCall).where(IdempotentCall.id == ids[2]))
                await db.commit()
            await _seed_answer(clients, "inserted-later", ttl_s=-3600)
        await original_sleep(0)

    monkeypatch.setattr(idempotency.asyncio, "sleep", interleave)
    result = await idempotency.prune_expired_idempotency(batch_size=2, pause_s=0)
    assert result.deleted == 3 and result.complete is True
    async with session_maker() as db:
        assert list((await db.scalars(select(IdempotentCall.key))).all()) == ["inserted-later"]


async def test_lock_timeout_rolls_back_batch(clients):
    async with session_maker() as db:
        if db.bind.dialect.name != "postgresql":
            pytest.skip("Postgres row lock behavior")
    row_id = await _seed_answer(clients, "locked-expired", ttl_s=-3600)
    async with session_maker() as holder:
        await holder.execute(select(IdempotentCall).where(IdempotentCall.id == row_id).with_for_update())
        from sqlalchemy.exc import DBAPIError
        with pytest.raises(DBAPIError):
            await idempotency.prune_expired_idempotency(pause_s=0)
        await holder.rollback()
    result = await idempotency.prune_expired_idempotency(pause_s=0)
    assert result.deleted == 1


async def test_live_pages_within_the_order_slack_do_not_stop_the_expiry_sweep(clients):
    for n in range(4):
        await _seed_answer(clients, f"live-{n}", ttl_s=idempotency._PRUNE_ORDER_SLACK_S // 2)
    await _seed_answer(clients, "expired-tail", ttl_s=-60)
    result = await idempotency.prune_expired_idempotency(batch_size=2, pause_s=0)
    assert (result.deleted, result.batches, result.complete, result.stopped) == (1, 3, True, "end")


async def test_counts_accumulate_from_page_metadata_not_aggregate_queries(clients):
    """Regression test for production timeout: counts must not require unbounded scans.

    The prune worker hit statement_timeout twice in production:
    1. First on the initial SELECT with expiry filter + LIMIT (fixed by ID-first pages).
    2. Then on the final COUNT(*) WHERE expired (fixed by accumulating within pages).

    This test verifies that eligible/deleted counts are derived from the bounded
    ID-page iteration, not from separate aggregate queries. The function must
    complete without issuing any COUNT(*) WHERE status='done' AND expires_at<cutoff.

    Contract: `eligible` = sum of expired rows found per metadata page;
    `complete` = whether the fixed upper-ID traversal finished.
    """
    for n in range(6):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)
    for n in range(4):
        await _seed_answer(clients, f"live-{n}")

    async with session_maker() as db:
        engine = db.bind.sync_engine

    def reject_unbounded_count(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        assert not ("count(" in sql and "idempotentcall" in sql), "unbounded retention COUNT"

    event.listen(engine, "before_cursor_execute", reject_unbounded_count)
    try:
        result = await idempotency.prune_expired_idempotency(batch_size=3, pause_s=0)
    finally:
        event.remove(engine, "before_cursor_execute", reject_unbounded_count)

    assert result.eligible == 6, "eligible must be accumulated from page metadata"
    assert result.deleted == 6, "all eligible rows should be deleted"
    assert result.complete is True, "traversal should complete"

    async with session_maker() as db:
        remaining = (await db.scalars(select(IdempotentCall.key))).all()
    assert set(remaining) == {f"live-{n}" for n in range(4)}


async def test_partial_sweep_exits_nonzero_without_final_count(clients, capsys, monkeypatch):
    """A bounded partial sweep must not attempt a final aggregate count.

    When max_batches is reached before traversal completes, the function returns
    complete=False. The worker exits 1 so the next run continues. This must happen
    without any full-table COUNT that could timeout and turn a successful partial
    sweep into a failed run.
    """
    for n in range(10):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)

    import json
    from types import SimpleNamespace
    from treg.worker import _idempotency_prune
    from cryptography.fernet import Fernet
    from treg.config import get_settings

    # The real worker verifies production key configuration, including on Postgres CI.
    monkeypatch.setenv("TREG_SECRET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    exit_code = await _idempotency_prune(SimpleNamespace(
        batch_size=2, max_batches=2, pause_seconds=0, dry_run=False,
    ))
    result = SimpleNamespace(**json.loads(capsys.readouterr().out.splitlines()[-1]))
    assert exit_code == 1


    assert result.deleted == 4, "should delete 2 batches × 2 rows"
    assert result.complete is False, "traversal incomplete"
    assert result.batches == 2, "stopped at max_batches"

    async with session_maker() as db:
        count = await db.scalar(select(func.count()).select_from(IdempotentCall))
    assert count == 6, "remaining rows from incomplete sweep"
    # The settings cache would keep the test's key for every later test (stored secrets then fail
    # to decrypt): restore the environment first, then drop the cached settings.
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_page_timeout_advances_cursor_and_continues(clients, monkeypatch):
    """A single page timeout must not fail the sweep: cursor advances and run continues.

    After a large prune with many dead tuples, the index scan finding N visible rows can
    timeout even with a bounded WHERE. The fix: skip the page (advance cursor by batch_size)
    and continue. The next cron run starts from the front, catching any skipped rows after
    autovacuum cleans the bloat. Consecutive timeouts (3+) do fail the run to avoid infinite
    loops on persistent issues.

    Contract: page_timeouts counts skipped pages; any skipped page leaves the sweep incomplete.
    """
    for n in range(6):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)

    class FakeQueryCanceledError(Exception):
        pass

    call_count = 0
    original_session_maker = idempotency.session_maker

    async def timeout_first_page():
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise FakeQueryCanceledError("statement timeout")
        async with original_session_maker() as db:
            yield db

    from contextlib import asynccontextmanager
    timeout_maker = asynccontextmanager(timeout_first_page)

    result = await idempotency.prune_expired_idempotency(
        batch_size=2, pause_s=0, make_session=lambda: timeout_maker()
    )

    assert result.page_timeouts == 1, "one page should have timed out"
    assert result.deleted >= 2, "should have deleted rows from non-timeout pages"
    assert result.complete is False, "skipped rows must not be reported as a successful sweep"


async def test_consecutive_page_timeouts_stop_sweep(clients, monkeypatch):
    """Three consecutive page timeouts stop the sweep to prevent infinite loops.

    If every page times out (persistent bloat or other issue), continuing would loop
    forever advancing cursors. Three consecutive timeouts is the threshold.
    """
    for n in range(10):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)

    class FakeQueryCanceledError(Exception):
        pass

    call_count = 0
    original_session_maker = idempotency.session_maker

    async def always_timeout():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            async with original_session_maker() as db:
                yield db
        else:
            raise FakeQueryCanceledError("statement timeout")

    from contextlib import asynccontextmanager
    timeout_maker = asynccontextmanager(always_timeout)

    result = await idempotency.prune_expired_idempotency(
        batch_size=2, pause_s=0, make_session=lambda: timeout_maker()
    )

    assert result.page_timeouts == 3, "should stop after 3 consecutive timeouts"
    assert result.complete is False, "incomplete due to consecutive timeouts"


# ---- trimming a live row's copy of an archived answer (finding 4, 2026-09-21) --------------------
async def _link(row_id: int, *, call_ref: str, archived: bytes | None, hash_only: bool = False,
                age_s: int = 3600) -> str:
    """Give a seeded retry row a call record and (optionally) the archive's copy of an answer."""
    from datetime import datetime, timedelta, timezone

    from treg import archive
    from treg.models import ArchiveKey, ArchiveSnapshot, CallRecord

    async with session_maker() as db:
        row = await db.get(IdempotentCall, row_id)
        row.call_ref = call_ref
        row.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=age_s)
        body_hash = archive.content_hash(archived if archived is not None else row.response_body)
        db.add(CallRecord(org_id=row.org_id, user_email="t@x.dev", tool_name="t", call_ref=call_ref, endpoint_id=EP, method="GET", path="/x",
                          status_code=200, archive_key_hash="key-" + call_ref, archive_content_hash=body_hash))
        if archived is not None:
            key = ArchiveKey(key_hash="key-" + call_ref, endpoint_id=EP)
            db.add(key)
            await db.flush()
            db.add(ArchiveSnapshot(key_id=key.id, content_hash=body_hash, size_bytes=len(archived),
                                   body=None if hash_only else archived, body_storage=None if hash_only else "db"))
        await db.commit()
        return body_hash


async def test_a_live_answer_the_archive_holds_drops_its_copy_and_still_replays(clients, platform_on):
    body = b'{"rows":[1,2,3]}'
    row_id = await _seed_answer(clients, "kept-twice", body=body)
    await _link(row_id, call_ref="call-twice", archived=body)
    dry = await idempotency.trim_archived_answers(dry_run=True, pause_s=0)
    assert (dry.trimmed, dry.bytes_freed) == (1, len(body))
    result = await idempotency.trim_archived_answers(pause_s=0)
    assert (result.trimmed, result.bytes_freed, result.complete) == (1, len(body), True)
    async with session_maker() as db:
        row = await db.get(IdempotentCall, row_id)
    assert row.response_body is None and row.archive_content_hash and row.archive_key_hash == "key-call-twice"
    before = await _balance(clients)
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "kept-twice"})
    assert replay.status_code == 200 and replay.content == body
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true" and await _balance(clients) == before
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 0       # nothing left to drop


@pytest.mark.parametrize("case", ["no_archive", "hash_only", "different_bytes", "too_young", "no_call_record"])
async def test_a_copy_is_kept_unless_the_archive_holds_the_same_bytes(clients, platform_on, case):
    body = b'{"mine":true}'
    row_id = await _seed_answer(clients, "keep-" + case, body=body)
    if case != "no_call_record":
        await _link(row_id, call_ref="call-" + case,
                    archived={"no_archive": None, "hash_only": body, "different_bytes": b'{"other":1}',
                              "too_young": body}[case],
                    hash_only=case == "hash_only", age_s=60 if case == "too_young" else 3600)
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 0
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, row_id)).response_body == body


async def test_bytes_on_file_reads_snapshots_by_key_never_by_a_shared_answer_hash(clients):
    """One common answer is shared by a large part of archivesnapshot, so a `content_hash IN`
    filter let the planner walk every snapshot of it and the trim page hit statement_timeout.
    The lookup goes through the keys and still matches each key to its own hash."""
    from treg import archive
    from treg.models import ArchiveKey, ArchiveSnapshot

    shared = archive.content_hash(b"[]")
    async with session_maker() as db:
        for n, storage in enumerate(["db", "r2", "both", "db", None]):
            key = ArchiveKey(key_hash=f"k{n}", endpoint_id=EP)
            db.add(key)
            await db.flush()
            db.add(ArchiveSnapshot(key_id=key.id, version=1, content_hash=shared, size_bytes=2,
                                   body=b"[]" if storage == "db" else None, body_storage=storage))
            db.add(ArchiveSnapshot(key_id=key.id, version=2, content_hash=f"own-{n}", size_bytes=1,
                                   body=b"x"))
        await db.commit()
        engine = db.bind.sync_engine
    asked = {(f"k{n}", shared) for n in range(5)} | {("k0", "own-1"), ("k1", "own-1"), ("missing", shared)}

    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "archivesnapshot" in statement.lower():
            seen.append(statement.lower())

    event.listen(engine, "before_cursor_execute", record)
    try:
        async with session_maker() as db:
            on_file = await archive.bytes_on_file(db, asked)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert set(on_file) == {("k0", shared), ("k1", shared), ("k2", shared), ("k3", shared), ("k1", "own-1")}
    assert seen and not any("content_hash in" in sql for sql in seen)


async def test_bytes_on_file_binds_each_chunk_of_keys_and_only_those(clients, monkeypatch):
    """Every statement binds its own chunk: the asked key hashes, then the ids of the keys found,
    two at a time, never the whole page and never a key nobody asked about. A version whose bytes
    live only in its `body_of` carrier is on file; a hash-only one is not."""
    from treg import archive
    from treg.models import ArchiveKey, ArchiveSnapshot

    monkeypatch.setattr(archive, "_ON_FILE_CHUNK", 2)
    ids: dict[str, int] = {}
    async with session_maker() as db:
        for name in ["c0", "c1", "c2", "c3", "c4", "unasked"]:
            key = ArchiveKey(key_hash=name, endpoint_id=EP)
            db.add(key)
            await db.flush()
            ids[name] = key.id
            db.add(ArchiveSnapshot(key_id=key.id, version=1, content_hash="hot" if name == "unasked" else f"h{name}",
                                   size_bytes=1, body=b"x", body_storage="db"))
        await db.flush()
        carrier = (await db.execute(select(ArchiveSnapshot.id).where(ArchiveSnapshot.key_id == ids["c4"]))).scalar_one()
        db.add(ArchiveSnapshot(key_id=ids["c4"], version=2, content_hash="carried", size_bytes=1, body_of=carrier))
        db.add(ArchiveSnapshot(key_id=ids["c3"], version=2, content_hash="hash-only", size_bytes=1))
        await db.commit()
        engine = db.bind.sync_engine
    asked = {(f"c{n}", f"hc{n}") for n in range(5)} | {
        ("c0", "hot"), ("c4", "carried"), ("c3", "hash-only"), ("missing", "hot")}
    key_hash_batches: list[set] = []
    key_id_batches: list[set] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        sql, bound = statement.lower(), set(parameters or ())
        if "from archivesnapshot" in sql:
            key_id_batches.append(bound & set(ids.values()))
        elif "from archivekey" in sql:
            key_hash_batches.append(bound)

    event.listen(engine, "before_cursor_execute", record)
    try:
        async with session_maker() as db:
            on_file = await archive.bytes_on_file(db, asked)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert set(on_file) == {(f"c{n}", f"hc{n}") for n in range(5)} | {("c4", "carried")}
    assert key_hash_batches == [{"c0", "c1"}, {"c2", "c3"}, {"c4", "missing"}]
    assert key_id_batches == [{ids["c0"], ids["c1"]}, {ids["c2"], ids["c3"]}, {ids["c4"]}]


async def test_the_trim_rechecks_the_one_snapshot_it_found(clients, platform_on, monkeypatch):
    """A key can have a long history, so the update re-checks the newest matching snapshot by id
    instead of searching every version. If that one goes meanwhile the row keeps its copy, even
    with the same answer in an older version; a trim that looks at the row again uses that one."""
    from treg import archive
    from treg.models import ArchiveKey, ArchiveSnapshot

    body = b'{"asked":"often"}'
    row_id = await _seed_answer(clients, "long-history", body=body)
    body_hash = await _link(row_id, call_ref="call-history", archived=body)
    async with session_maker() as db:
        key_id = (await db.execute(select(ArchiveKey.id).where(ArchiveKey.key_hash == "key-call-history"))).scalar_one()
        newest = ArchiveSnapshot(key_id=key_id, version=2, content_hash=body_hash, size_bytes=len(body), body=body)
        db.add(newest)
        await db.commit()
        newest_id = newest.id
    real = archive.bytes_on_file

    async def newest_goes_after_the_check(db_, pairs):
        found = await real(db_, pairs)
        assert found == {("key-call-history", body_hash): newest_id}
        async with session_maker() as other:
            await other.delete(await other.get(ArchiveSnapshot, newest_id))
            await other.commit()
        return found

    monkeypatch.setattr(archive, "bytes_on_file", newest_goes_after_the_check)
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 0
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, row_id)).response_body == body
    monkeypatch.setattr(archive, "bytes_on_file", real)
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 1


async def test_a_trimmed_answer_the_archive_lost_answers_410_and_never_runs_again(clients, platform_on):
    from treg.models import ArchiveSnapshot

    body = b'{"gone":"soon"}'
    row_id = await _seed_answer(clients, "lost-later", body=body)
    await _link(row_id, call_ref="call-lost", archived=body)
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 1
    async with session_maker() as db:
        await db.execute(delete(ArchiveSnapshot))
        await db.commit()
    before = await _balance(clients)
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "lost-later"})
    assert replay.status_code == 410 and replay.json()["detail"]["error"] == "idempotency_response_lost"
    assert replay.json()["detail"]["call_id"] == "call-lost" and await _balance(clients) == before


@pytest.mark.parametrize("trim_before, trimmed", [
    ("FROM archivesnapshot", 1), ("FOR UPDATE", 1), ("UPDATE archivesnapshot", 0)])
async def test_a_body_prune_racing_the_trim_never_loses_the_only_copy(
        clients, platform_on, monkeypatch, trim_before, trimmed):
    """The trim runs inside a body prune: after the prune chose its keys, or after its look without
    locks, so the prune must see the answer the retry row now needs; or as the prune strips, holding the key, so the trim must leave
    the row its own copy. Either way the replay still answers."""
    from contextlib import asynccontextmanager

    from treg import archive
    from treg.config import get_settings
    from treg.infra import db as infra_db
    from treg.models import ArchiveKey, ArchiveSnapshot

    if trim_before != "FROM archivesnapshot" and session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
    body = b'{"paid":"once"}'
    row_id = await _seed_answer(clients, "only-copy", body=body)
    await _link(row_id, call_ref="call-only", archived=body)
    async with session_maker() as db:
        key = (await db.execute(select(ArchiveKey).where(ArchiveKey.key_hash == "key-call-only"))).scalar_one()
        key.ttl_s = archive.TTL_NEVER                    # every body but the newest may go
        for version in (2, 3):
            newer = b'{"v":%d}' % version
            db.add(ArchiveSnapshot(key_id=key.id, version=version, content_hash=archive.content_hash(newer),
                                   size_bytes=len(newer), body=newer, body_storage="db"))
        await db.commit()
    real, trims = infra_db.background_session_maker, []

    @asynccontextmanager
    async def trim_meanwhile():
        async with real() as db:
            execute = db.execute

            async def watched(statement, *args, **kwargs):
                if not trims and trim_before in str(statement.compile(dialect=postgresql.dialect())):
                    trims.append(None)
                    trims[0] = await idempotency.trim_archived_answers(pause_s=0)
                return await execute(statement, *args, **kwargs)
            db.execute = watched
            yield db
    monkeypatch.setattr(infra_db, "background_session_maker", trim_meanwhile)

    assert await archive.prune_once() == (1 if trimmed else 2)      # version 1 stays when it is needed
    assert trims[0].trimmed == trimmed
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "only-copy"})
    assert (replay.status_code, replay.content) == (200, body)


async def test_a_body_prune_and_an_erasure_of_the_same_key_do_not_deadlock(clients, platform_on, monkeypatch):
    """The prune holds the key when an erasure of it starts: the erasure deletes the snapshots and
    waits for the key. The prune leaves those snapshots alone, so the erasure goes through."""
    import asyncio
    from contextlib import asynccontextmanager

    from treg import archive
    from treg.config import get_settings
    from treg.domain.governance.teams import erase_archive_keys
    from treg.infra import db as infra_db
    from treg.models import ArchiveKey, ArchiveSnapshot

    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL's")
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
    async with session_maker() as db:
        key = ArchiveKey(key_hash="key-erased", endpoint_id=EP, ttl_s=archive.TTL_NEVER)
        db.add(key)
        await db.flush()
        key_id = key.id
        for version in (1, 2):
            db.add(ArchiveSnapshot(key_id=key_id, version=version, content_hash=f"h{version}", size_bytes=1,
                                   body=b"x", body_storage="db"))
        await db.commit()

    erasing_pid = asyncio.get_running_loop().create_future()

    async def erase():
        async with session_maker() as db:
            erasing_pid.set_result((await db.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            erased = await erase_archive_keys(db, [key_id])
            await db.commit()
            return erased
    real, erasures = infra_db.background_session_maker, []

    @asynccontextmanager
    async def erase_meanwhile():
        async with real() as db:
            execute = db.execute

            async def watched(statement, *args, **kwargs):
                result = await execute(statement, *args, **kwargs)
                if not erasures and "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect())):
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
    monkeypatch.setattr(infra_db, "background_session_maker", erase_meanwhile)

    assert await archive.prune_once() == 0
    assert await erasures[0] == 1


async def test_a_replay_reads_the_version_that_kept_the_bytes(clients, platform_on):
    """The endpoint stopped keeping bodies, so a newer version of the same answer is hash-only: the
    trim relied on the older version's bytes, and the replay reads those."""
    from treg.models import ArchiveKey, ArchiveSnapshot

    body = b'{"kept":"in v1"}'
    row_id = await _seed_answer(clients, "older-bytes", body=body)
    body_hash = await _link(row_id, call_ref="call-older", archived=body)
    async with session_maker() as db:
        key_id = (await db.execute(select(ArchiveKey.id).where(ArchiveKey.key_hash == "key-call-older"))).scalar_one()
        db.add(ArchiveSnapshot(key_id=key_id, version=2, content_hash=body_hash, size_bytes=len(body)))
        await db.commit()
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 1
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "older-bytes"})
    assert (replay.status_code, replay.content) == (200, body)


async def test_a_trimmed_replay_reads_the_archive_with_no_db_connection_held(
        clients, platform_on, monkeypatch, connections_held_here):
    """Non-negotiable 3: the replay lookup runs inside the request's session, and the archive read
    can go to object storage. The read happens after that session closes."""
    from treg import archive

    body = b'{"rows":[4,5,6]}'
    row_id = await _seed_answer(clients, "pool-check", body=body)
    await _link(row_id, call_ref="call-pool", archived=body)
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 1
    held: list[int] = []
    real = archive.answer_bytes

    async def watched(*a, **kw):
        held.append(connections_held_here())
        return await real(*a, **kw)
    monkeypatch.setattr(archive, "answer_bytes", watched)
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "pool-check"})
    assert replay.status_code == 200 and replay.content == body
    assert held == [0], held


@pytest.mark.parametrize("trimmed", [False, True])
async def test_a_large_answer_replays_whole(clients, platform_on, trimmed):
    body = b'{"rows":[' + b",".join(b'{"n":%d,"t":"%s"}' % (i, b"z" * 90) for i in range(1000)) + b"]}"
    assert len(body) > 100_000
    row_id = await _seed_answer(clients, "large-" + str(trimmed), body=body)
    if trimmed:
        await _link(row_id, call_ref="call-large", archived=body)
        assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 1
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "large-" + str(trimmed)})
    assert replay.status_code == 200 and replay.content == body
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true"


async def test_the_trim_resumes_after_the_rows_it_decided_and_stops_at_young_ones(clients, platform_on):
    old_a = await _seed_answer(clients, "resume-a", body=b'{"a":1}')
    await _link(old_a, call_ref="call-resume-a", archived=b'{"a":1}')
    young = await _seed_answer(clients, "resume-young", body=b'{"y":1}')
    await _link(young, call_ref="call-resume-young", archived=b'{"y":1}', age_s=60)
    old_c = await _seed_answer(clients, "resume-c", body=b'{"c":1}')
    await _link(old_c, call_ref="call-resume-c", archived=b'{"c":1}')
    first = await idempotency.trim_archived_answers(pause_s=0)
    assert (first.trimmed, first.resume_after) == (2, old_a)   # c is trimmed, but the young row pins the place
    again = await idempotency.trim_archived_answers(pause_s=0, after=first.resume_after)
    assert (again.start_after, again.examined, again.trimmed) == (old_a, 0, 0)
    assert (await idempotency.trim_archived_answers(pause_s=0, after=young)).stopped == "end"


async def test_a_trim_with_only_young_rows_left_stops_without_reading_them(clients, platform_on):
    await _seed_answer(clients, "only-young", body=b'{"y":2}', ttl_s=idempotency.IDEMPOTENCY_WINDOW_S)
    result = await idempotency.trim_archived_answers(pause_s=0)
    assert (result.stopped, result.complete, result.examined, result.resume_after) == ("young", True, 0, 0)


async def test_a_long_call_finished_after_a_lease_renewal_does_not_end_the_walk(clients, platform_on):
    """Its `created_at` is the last renewal, but it was claimed long ago (`expires_at` less the window)."""
    from datetime import datetime, timedelta, timezone

    finished = await _seed_answer(clients, "long-call", body=b'{"l":1}')   # claimed 23 hours ago
    await _link(finished, call_ref="call-long-call", archived=b'{"l":1}', age_s=30)
    behind = await _linked_answers(clients, "behind-long-call", 1)
    result = await idempotency.trim_archived_answers(pause_s=0, batch_size=1)
    assert (result.stopped, result.trimmed, result.resume_after) == ("end", 1, 0)
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, behind[0])).response_body is None
        row = await db.get(IdempotentCall, finished)
        row.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        await db.commit()
    assert (await idempotency.trim_archived_answers(pause_s=0)).resume_after == behind[0]


@pytest.mark.parametrize("dead", ["expired", "stale"])
async def test_a_dead_pending_claim_does_not_hold_the_trim_place(clients, platform_on, dead):
    from datetime import datetime, timedelta, timezone

    claim = await _seed_answer(clients, "dead-claim", status="pending",
                               ttl_s=-3600 if dead == "expired" else 3600)
    async with session_maker() as db:
        row = await db.get(IdempotentCall, claim)
        row.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=idempotency.IDEMPOTENCY_STALE_PENDING_S + 60)   # no renewal since: its owner stopped
        await db.commit()
    behind = await _linked_answers(clients, "behind-dead-claim", 1)
    result = await idempotency.trim_archived_answers(pause_s=0, batch_size=1)
    assert (result.trimmed, result.resume_after) == (1, behind[0])
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, claim)).status == "pending"   # passed over, not removed


def _watch_body_reads(on_read):
    """Call `on_read(row_ids)` after every query that fetches response bodies."""
    def after(conn, cursor, statement, params, context, executemany):
        head = statement.upper().split("FROM", 1)[0]
        if head.split() == ["SELECT", "IDEMPOTENTCALL.ID,", "IDEMPOTENTCALL.RESPONSE_BODY"]:
            on_read(list(params))
    engine = session_maker.kw["bind"].sync_engine
    event.listen(engine, "after_cursor_execute", after)
    return lambda: event.remove(engine, "after_cursor_execute", after)


async def _sized_answers(clients, sizes) -> dict[int, int]:
    """Archived retry rows with bodies of the given sizes -> {row id: size}."""
    seeded = {}
    for n, size in enumerate(sizes):
        body = bytes([65 + n]) * size
        row_id = await _seed_answer(clients, f"sized-{n}", body=body)
        await _link(row_id, call_ref=f"call-sized-{n}", archived=body)
        seeded[row_id] = size
    return seeded


@pytest.mark.parametrize("room, reads", [(1, 5), (40, 3), (10_000, 1)])
async def test_the_trim_reads_a_pages_bodies_in_groups_bounded_by_size(
        clients, platform_on, monkeypatch, room, reads):
    seeded = await _sized_answers(clients, (20, 20, 20, 15, 100))      # at 40: 20+20, 20+15, 100
    monkeypatch.setattr(idempotency, "_TRIM_READ_BYTES", room)
    groups = []
    stop = _watch_body_reads(groups.append)
    try:
        result = await idempotency.trim_archived_answers(pause_s=0)
    finally:
        stop()
    assert sorted(i for ids in groups for i in ids) == sorted(seeded) and len(groups) == reads
    for ids in groups:
        assert len(ids) == 1 or sum(seeded[i] for i in ids) <= room
    assert (result.trimmed, result.bytes_freed, result.resume_after) == (5, 175, max(seeded))


async def _linked_answers(clients, prefix: str, count: int) -> list[int]:
    ids = []
    for n in range(count):
        body = b'{"%s":%d}' % (prefix.encode(), n)
        row_id = await _seed_answer(clients, f"{prefix}-{n}", body=body)
        await _link(row_id, call_ref=f"call-{prefix}-{n}", archived=body)
        ids.append(row_id)
    return ids


async def test_an_erasure_while_the_trim_runs_is_never_undone(clients, platform_on, monkeypatch):
    """The erasure commits after the trim hashed the answer and before its UPDATE, and the archive
    keeps the bytes. The row must keep saying "erased", never point at the archived answer."""
    from treg import archive

    [row_id] = await _linked_answers(clients, "erased", 1)
    real = archive.lock_keys_for_share

    async def erase_then_lock(db, hashes):
        async with session_maker() as other:
            row = await other.get(IdempotentCall, row_id)
            assert await idempotency.erase_replays(other, row.org_id, [row.call_ref]) == 1
            await other.commit()
        return await real(db, hashes)
    monkeypatch.setattr(archive, "lock_keys_for_share", erase_then_lock)
    result = await idempotency.trim_archived_answers(pause_s=0)
    assert result.trimmed == 0
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, row_id)).archive_content_hash is None
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "erased-0"})
    assert replay.status_code == 410 and replay.json()["detail"]["error"] == "erased"


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _advance_on_trim_update(clock: _Clock, seconds: float):
    """Move `clock` on after every trim UPDATE: a page whose updates are slow."""
    def after(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE IDEMPOTENTCALL"):
            clock.now += seconds
    engine = session_maker.kw["bind"].sync_engine
    event.listen(engine, "after_cursor_execute", after)
    return lambda: event.remove(engine, "after_cursor_execute", after)


async def test_the_trim_stops_at_its_time_budget_between_pages_and_keeps_its_place(clients, platform_on):
    ids = await _linked_answers(clients, "budget", 3)
    clock = _Clock()
    stop = _advance_on_trim_update(clock, 6)
    try:
        result = await idempotency.trim_archived_answers(pause_s=0, batch_size=1, max_seconds=10, clock=clock)
    finally:
        stop()
    assert (result.stopped, result.complete, result.batches, result.trimmed) == ("budget", False, 2, 2)
    assert result.resume_after == ids[1]
    rest = await idempotency.trim_archived_answers(pause_s=0, after=result.resume_after)
    assert (rest.trimmed, rest.resume_after) == (1, ids[2])


def _wrapped(message: str) -> DBAPIError:
    return DBAPIError("SELECT 1", {}, SerializationError(message))


def _replica_failing_on(read: int, error: Exception, times: int = 1):
    """A read session whose `read`-th opening, and the `times` - 1 after it, fail with `error`."""
    opened = 0

    @asynccontextmanager
    async def read_session():
        nonlocal opened
        opened += 1
        async with session_maker() as db:
            if read <= opened < read + times:
                raise error
            yield db
    return read_session


# A statement's error arrives wrapped by SQLAlchemy; one raised while a stream is read arrives bare.
@pytest.mark.parametrize("wrap", [_wrapped, SerializationError])
async def test_a_replica_conflict_that_lasts_ends_the_trim_and_the_next_run_resumes(
        clients, platform_on, monkeypatch, wrap):
    monkeypatch.setattr(idempotency, "_CONFLICT_WAITS_S", (0.01, 0.01))
    ids = await _linked_answers(clients, "conflict", 3)
    saved = []

    async def save(resume_after):
        saved.append(resume_after)
    result = await idempotency.trim_archived_answers(
        pause_s=0, batch_size=1, on_progress=save,
        make_read_session=_replica_failing_on(
            2, wrap("canceling statement due to conflict with recovery"), times=3))
    assert (result.stopped, result.complete, result.trimmed, result.resume_after) == ("conflict", False, 1, ids[0])
    assert saved == [ids[0]]
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, ids[1])).response_body is not None
    rest = await idempotency.trim_archived_answers(pause_s=0, after=result.resume_after)
    assert (rest.trimmed, rest.resume_after) == (2, ids[2])


async def test_a_replica_conflict_that_passes_gets_the_page_again_with_no_session_open(
        clients, platform_on, monkeypatch):
    ids = await _linked_answers(clients, "passing", 3)
    waits, open_sessions = [], 0

    @asynccontextmanager
    async def counted():
        nonlocal open_sessions
        async with session_maker() as db:
            open_sessions += 1
            try:
                yield db
            finally:
                open_sessions -= 1

    async def sleep(seconds):
        if seconds:
            waits.append((seconds, open_sessions))
    monkeypatch.setattr(idempotency.asyncio, "sleep", sleep)
    result = await idempotency.trim_archived_answers(
        pause_s=0, batch_size=1, make_session=counted, make_read_session=_replica_failing_on(
            2, _wrapped("canceling statement due to conflict with recovery"), times=3))
    assert waits == [(s, 0) for s in idempotency._CONFLICT_WAITS_S]
    assert (result.trimmed, result.examined, result.batches, result.resume_after) == (3, 3, 3, ids[2])
    assert result.complete


@pytest.mark.parametrize("error", [
    _wrapped("canceling statement due to conflict with recovery"), InterfaceError("connection is closed")])
async def test_a_replica_conflict_does_not_wait_past_the_time_budget(clients, platform_on, error):
    ids = await _linked_answers(clients, "no-time", 2)
    result = await idempotency.trim_archived_answers(
        pause_s=0, batch_size=1, max_seconds=idempotency._CONFLICT_WAITS_S[0], clock=_Clock(),
        make_read_session=_replica_failing_on(2, error))
    assert (result.stopped, result.trimmed, result.resume_after) == ("conflict", 1, ids[0])


async def test_a_wait_that_overruns_the_budget_ends_the_run_before_the_first_page(
        clients, platform_on, monkeypatch):
    await _linked_answers(clients, "overrun", 1)
    clock = _Clock()

    async def sleep(seconds):
        clock.now += seconds + 1
    monkeypatch.setattr(idempotency.asyncio, "sleep", sleep)
    result = await idempotency.trim_archived_answers(
        pause_s=0, max_seconds=idempotency._CONFLICT_WAITS_S[0] + 0.5, clock=clock,
        make_read_session=_replica_failing_on(1, _wrapped("canceling statement due to conflict with recovery")))
    assert (result.stopped, result.examined, result.trimmed, result.resume_after) == ("budget", 0, 0, 0)


@pytest.mark.parametrize("times", [1, 3])
async def test_a_connection_the_replica_closed_mid_page_gets_the_page_again(
        clients, platform_on, monkeypatch, times):
    """A replica ends a session it catches between two fetches; the client sees a closed connection."""
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("needs a server that can end a connection")
    monkeypatch.setattr(idempotency, "_CONFLICT_WAITS_S", (0.01, 0.01))
    ids = await _linked_answers(clients, "closed", 2)
    ended = 0

    @asynccontextmanager
    async def read_session():
        async with session_maker() as db:
            real = db.stream

            async def stream(*args, **kwargs):
                nonlocal ended
                rows = await real(*args, **kwargs)
                if ended < times:
                    ended += 1
                    pid = (await (await db.connection()).get_raw_connection()).driver_connection.get_server_pid()
                    async with session_maker() as other:
                        await other.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
                return rows
            db.stream = stream
            yield db

    run = idempotency.trim_archived_answers(pause_s=0, make_read_session=read_session)
    if times > 2:
        with pytest.raises(Exception) as failed:
            await run
        assert infra_db.is_connection_lost(failed.value)
        return
    result = await run
    assert (result.trimmed, result.resume_after, result.complete) == (2, ids[1], True)


@pytest.mark.parametrize("error, lost", [
    (ConnectionDoesNotExistError("connection was closed in the middle of operation"), True),
    (InterfaceError("cannot perform operation: connection is closed"), True),
    (InterfaceError("cannot call PreparedStatement.fetch(): the prepared statement is closed"), False),
    (ProtocolViolationError("bad message"), False),
    (ConnectionRejectionError("rejected"), False),
    (SerializationError("canceling statement due to conflict with recovery"), False)])
def test_only_a_connection_that_went_away_counts_as_lost(error, lost):
    assert infra_db.is_connection_lost(error) is lost
    assert infra_db.is_connection_lost(DBAPIError("SELECT 1", {}, error)) is lost


async def test_any_other_replica_failure_still_fails_the_trim(clients, platform_on):
    await _linked_answers(clients, "broken", 1)
    with pytest.raises(DBAPIError):
        await idempotency.trim_archived_answers(
            pause_s=0, make_read_session=_replica_failing_on(1, _wrapped("could not serialize access")))


async def test_the_time_budget_stops_inside_a_slow_page_and_resumes_at_the_first_row_left(clients, platform_on):
    ids = await _linked_answers(clients, "slow-page", 3)
    clock = _Clock()
    stop = _advance_on_trim_update(clock, 7)
    try:
        result = await idempotency.trim_archived_answers(pause_s=0, max_seconds=10, clock=clock)
    finally:
        stop()
    assert (result.stopped, result.trimmed, result.resume_after, result.batches) == ("budget", 2, ids[1], 1)
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, ids[2])).response_body is not None   # committed up to the stop
    rest = await idempotency.trim_archived_answers(pause_s=0, after=result.resume_after)
    assert (rest.trimmed, rest.resume_after) == (1, ids[2])


@pytest.mark.parametrize("spent_on_read", [1, 2])
async def test_the_time_budget_stops_between_body_reads_and_resumes_at_the_first_row_undecided(
        clients, platform_on, monkeypatch, spent_on_read):
    seeded = await _sized_answers(clients, (20, 20, 20))
    different = min(seeded)                        # its bytes differ from the archive's: decided once read
    async with session_maker() as db:
        (await db.get(IdempotentCall, different)).response_body = b"changed"
        await db.commit()
    monkeypatch.setattr(idempotency, "_TRIM_READ_BYTES", 1)
    clock, reads = _Clock(), []

    def on_read(ids):
        reads.append(ids)
        if len(reads) == spent_on_read:
            clock.now += 11

    stop = _watch_body_reads(on_read)
    try:
        result = await idempotency.trim_archived_answers(pause_s=0, max_seconds=10, clock=clock)
    finally:
        stop()
    assert len(reads) == spent_on_read
    assert (result.stopped, result.complete, result.trimmed) == ("budget", False, 0)
    assert result.resume_after == different
    rest = await idempotency.trim_archived_answers(pause_s=0, after=result.resume_after)
    assert (rest.trimmed, rest.resume_after) == (2, max(seeded))


async def test_a_renewed_pending_claim_neither_ends_the_trim_nor_is_passed_over(clients, platform_on):
    pending = await _seed_answer(clients, "renewed-claim", status="pending")   # its lease just renewed created_at
    old = await _linked_answers(clients, "after-claim", 1)
    for _ in range(2):
        result = await idempotency.trim_archived_answers(pause_s=0, batch_size=1)
        assert result.resume_after < pending
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, old[0])).response_body is None
    assert result.trimmed == 0 and result.stopped == "end"   # the second pass had nothing left to drop


async def test_a_row_whose_archive_key_was_held_is_tried_again_from_the_saved_place(clients, platform_on, monkeypatch):
    from treg import archive

    ids = await _linked_answers(clients, "held-key", 2)
    real = archive.lock_keys_for_share

    async def first_key_held(session, key_hashes):
        return (await real(session, key_hashes)) - {"key-call-held-key-0"}
    monkeypatch.setattr(archive, "lock_keys_for_share", first_key_held)
    first = await idempotency.trim_archived_answers(pause_s=0)
    assert (first.trimmed, first.resume_after) == (1, 0)
    monkeypatch.setattr(archive, "lock_keys_for_share", real)
    again = await idempotency.trim_archived_answers(pause_s=0, after=first.resume_after)
    assert (again.trimmed, again.resume_after) == (1, ids[1])


async def test_each_committed_page_reports_its_place_before_a_later_page_fails(clients, platform_on):
    ids = await _linked_answers(clients, "progress", 2)
    opened = 0

    def failing_on_third_session():
        nonlocal opened
        opened += 1
        if opened == 3:  # the cutoff read, page one, then page two
            raise RuntimeError("page two is unreadable")
        return session_maker()
    saved: list[int] = []

    async def save(after: int) -> None:
        saved.append(after)
    with pytest.raises(RuntimeError):
        await idempotency.trim_archived_answers(pause_s=0, batch_size=1, on_progress=save,
                                                make_session=failing_on_third_session)
    assert saved == [ids[0]]
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, ids[0])).response_body is None


async def test_a_cursor_past_the_table_starts_the_trim_from_the_front(clients, platform_on):
    row_id = await _seed_answer(clients, "restored", body=b'{"r":1}')
    await _link(row_id, call_ref="call-restored", archived=b'{"r":1}')
    result = await idempotency.trim_archived_answers(pause_s=0, after=row_id + 1000)
    assert (result.start_after, result.trimmed) == (0, 1)


async def _prune_command(monkeypatch, **args):
    from types import SimpleNamespace

    from cryptography.fernet import Fernet

    from treg.config import get_settings
    from treg.worker import _idempotency_prune

    # The real worker verifies production key configuration, including on Postgres CI.
    monkeypatch.setenv("TREG_SECRET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        return await _idempotency_prune(SimpleNamespace(
            **{"batch_size": 200, "max_batches": 10000, "pause_seconds": 0, "dry_run": False, **args}))
    finally:
        # Restore the environment first, then drop the cached settings (see the sweep test above).
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_the_prune_command_saves_the_trim_place_for_the_next_run(clients, platform_on, capsys, monkeypatch):
    import json

    from treg import ratestore
    from treg.worker import TRIM_CURSOR_KEY, TRIM_CURSOR_NS

    row_id = await _seed_answer(clients, "saved-place", body=b'{"s":1}')
    await _link(row_id, call_ref="call-saved-place", archived=b'{"s":1}')
    assert await _prune_command(monkeypatch) == 0
    first = json.loads(capsys.readouterr().out.splitlines()[-1])["trim"]
    assert (first["trimmed"], first["resume_after"]) == (1, row_id)
    async with session_maker() as db:
        assert await ratestore.kv_get(db, TRIM_CURSOR_NS, TRIM_CURSOR_KEY) == {"after": row_id}
    assert await _prune_command(monkeypatch) == 0
    second = json.loads(capsys.readouterr().out.splitlines()[-1])["trim"]
    assert (second["start_after"], second["examined"]) == (row_id, 0)


async def test_a_table_larger_than_the_page_budget_exits_zero_once_the_expired_rows_are_gone(
        clients, capsys, monkeypatch):
    import json

    for n in range(4):
        await _seed_answer(clients, f"expired-{n}", ttl_s=-3600)
    for n in range(10):
        await _seed_answer(clients, f"live-{n}", ttl_s=idempotency.IDEMPOTENCY_WINDOW_S)
    assert await _prune_command(monkeypatch, batch_size=2, max_batches=4, skip_trim=True) == 0
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (out["deleted"], out["batches"], out["complete"], out["stopped"]) == (4, 3, True, "unexpired")
    async with session_maker() as db:
        assert set((await db.scalars(select(IdempotentCall.key))).all()) == {f"live-{n}" for n in range(10)}


async def test_a_prune_run_that_finds_another_running_does_nothing(clients, capsys, monkeypatch):
    import json
    from contextlib import asynccontextmanager

    from treg.infra import db as infra_db

    @asynccontextmanager
    async def taken(key):
        yield False
    monkeypatch.setattr(infra_db, "only_one_run", taken)
    await _seed_answer(clients, "left-alone", ttl_s=-3600)
    assert await _prune_command(monkeypatch) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"stopped": "busy"}
    async with session_maker() as db:
        assert await db.scalar(select(func.count()).select_from(IdempotentCall)) == 1


async def test_a_dry_run_never_moves_the_saved_trim_place(clients, platform_on, capsys, monkeypatch):
    from treg import ratestore
    from treg.worker import TRIM_CURSOR_KEY, TRIM_CURSOR_NS

    await _linked_answers(clients, "dry-place", 2)
    assert await _prune_command(monkeypatch, dry_run=True) == 0
    async with session_maker() as db:
        assert await ratestore.kv_get(db, TRIM_CURSOR_NS, TRIM_CURSOR_KEY) is None


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_place_past_the_table_is_reset_even_when_the_pass_stops_at_once(
        clients, platform_on, capsys, monkeypatch, dry_run):
    from treg import ratestore
    from treg.worker import TRIM_CURSOR_KEY, TRIM_CURSOR_NS

    young = await _seed_answer(clients, "young-after-restore", ttl_s=idempotency.IDEMPOTENCY_WINDOW_S)
    async with session_maker() as db:
        await ratestore.kv_put(db, TRIM_CURSOR_NS, TRIM_CURSOR_KEY, {"after": young + 100}, ttl_s=3600)
        await db.commit()
    assert await _prune_command(monkeypatch, dry_run=dry_run) == 0
    async with session_maker() as db:
        saved = await ratestore.kv_get(db, TRIM_CURSOR_NS, TRIM_CURSOR_KEY)
    assert saved == ({"after": young + 100} if dry_run else {"after": 0})


@pytest.mark.parametrize("bad", [{"trim_after": -1}, {"trim_max_seconds": 0.0},
                                 {"trim_max_seconds": float("nan")}, {"trim_max_seconds": float("inf")}])
async def test_bad_trim_options_are_refused_before_the_prune_deletes_anything(clients, monkeypatch, bad):
    await _seed_answer(clients, "expired-but-kept", ttl_s=-3600)
    with pytest.raises(ValueError):
        await _prune_command(monkeypatch, **bad)
    async with session_maker() as db:
        assert await db.scalar(select(func.count()).select_from(IdempotentCall)) == 1


@pytest.mark.parametrize("argv", [["--trim-after", "-1"], ["--trim-max-seconds", "0"],
                                  ["--trim-max-seconds", "nan"], ["--trim-max-seconds", "-5"]])
def test_the_command_line_refuses_bad_trim_options(argv):
    from treg import worker

    with pytest.raises(SystemExit) as exit_:
        worker.main(["idempotency", "prune", *argv])
    assert exit_.value.code == 2


def _postgres_only():
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("advisory locks and row locks need PostgreSQL")


async def test_the_run_lock_takes_no_slot_of_a_one_connection_pool(clients, monkeypatch):
    _postgres_only()
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from treg.infra import db as infra_db

    await _seed_answer(clients, "one-slot", ttl_s=-3600)
    one = create_async_engine(session_maker.kw["bind"].url, pool_size=1, max_overflow=0, pool_timeout=2)
    try:
        one_slot = async_sessionmaker(one, expire_on_commit=False)
        monkeypatch.setattr(infra_db, "session_maker", one_slot)   # the API pool, configured to one slot
        async with infra_db.only_one_run(0x74657374) as alone:
            assert alone
            pruned = await idempotency.prune_expired_idempotency(pause_s=0, make_session=one_slot)
            trimmed = await idempotency.trim_archived_answers(pause_s=0, make_session=one_slot)
    finally:
        await one.dispose()
    assert (pruned.deleted, pruned.complete, trimmed.complete) == (1, True, True)


async def test_a_second_prune_run_on_postgres_answers_busy_and_deletes_nothing(clients, capsys, monkeypatch):
    _postgres_only()
    import json

    from sqlalchemy import text

    from treg.worker import IDEMPOTENCY_RUN_LOCK_KEY

    await _seed_answer(clients, "busy-on-pg", ttl_s=-3600)
    async with session_maker.kw["bind"].connect() as other:
        assert (await other.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                    {"k": IDEMPOTENCY_RUN_LOCK_KEY})).scalar_one()
        try:
            assert await _prune_command(monkeypatch) == 0
        finally:
            await other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": IDEMPOTENCY_RUN_LOCK_KEY})
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"stopped": "busy"}
    async with session_maker() as db:
        assert await db.scalar(select(func.count()).select_from(IdempotentCall)) == 1


async def test_the_run_lock_outlives_an_idle_session_timeout(clients):
    """A database-wide `idle_session_timeout` must not end the lock session while the run goes on."""
    _postgres_only()
    import asyncio

    from sqlalchemy import text

    from treg.infra.db import only_one_run

    async with session_maker() as db:
        name = await db.scalar(text("SELECT current_database()"))
        await db.execute(text(f'ALTER DATABASE "{name}" SET idle_session_timeout = \'300ms\''))
        await db.commit()
    try:
        async with only_one_run(0x69646C65) as first:
            assert first
            await asyncio.sleep(0.8)
            async with only_one_run(0x69646C65) as second:
                assert not second
    finally:
        async with session_maker() as db:
            await db.execute(text(f'ALTER DATABASE "{name}" RESET idle_session_timeout'))
            await db.commit()


async def test_an_archive_key_locked_on_postgres_is_trimmed_by_the_next_pass(clients, platform_on):
    _postgres_only()
    from treg.models import ArchiveKey

    ids = await _linked_answers(clients, "pg-held", 1)
    async with session_maker() as holder:
        await holder.execute(select(ArchiveKey).where(ArchiveKey.key_hash == "key-call-pg-held-0")
                             .with_for_update())
        first = await idempotency.trim_archived_answers(pause_s=0)
        await holder.rollback()
    assert (first.trimmed, first.resume_after) == (0, 0)
    again = await idempotency.trim_archived_answers(pause_s=0, after=first.resume_after)
    assert (again.trimmed, again.resume_after) == (1, ids[0])
