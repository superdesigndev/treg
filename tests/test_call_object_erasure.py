"""An erasure of named calls, or of all that a team has stored so far, where calls are kept as one object
each: with a row here, in ClickHouse only, or with none."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from treg import audit
from treg.application import call_data_erasure, call_object_worker, call_objects
from treg.call_frames import pack
from treg.config import get_settings
from treg.domain.governance import call_object_jobs as jobs, call_removals
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, call_name
from treg.models import CallRecord
from treg.timeutil import utcnow_naive
from test_call_data_erasure_old_calls import HOUR, answers_on_file, kept_as_object, keys_left, removals
from test_call_object_worker import Bucket, bucket, minutes_pass, pending  # noqa: F401
from test_call_objects import frame, no_bucket  # noqa: F401
from test_old_calls import (  # noqa: F401 - fixtures
    LINE, call, ch, clickhouse_login, copy, drop_old_calls, failing, needs_clickhouse, store, team, text_column)

A, B = "a" * 32, "b" * 32
on_postgres = pytest.mark.skipif(not get_settings().database_url.startswith("postgresql"), reason="SQLite has no advisory locks")


def keep(bucket: Bucket, org: int, *refs: str, called_at=LINE) -> None:
    for ref in refs:
        bucket.objects[call_name(org, ref)] = (pack(frame(org, ref, called_at=called_at.isoformat())), utcnow_naive())


async def erase(org: int, *refs: str) -> tuple[call_data_erasure.Plan, call_data_erasure.ExecuteResult]:
    plan = await call_data_erasure.dry_run(org, list(refs))
    assert plan.errors == []
    result = await call_data_erasure.execute(org, list(refs), plan.fingerprint)
    assert result.errors == []
    return plan, result


async def texts() -> dict[str, tuple]:
    async with session_maker() as db:
        return {ref: rest for ref, *rest in (await db.execute(select(
            CallRecord.call_ref, CallRecord.request_text, CallRecord.archive_key_hash)
            .where(CallRecord.request_text.is_not(None)))).all()}


async def test_a_named_call_goes_with_its_children_and_its_answering_parent(clients, team, bucket):
    """Its question's key belongs to the call that is kept the old way, and stays."""
    refs = [B, f"{B}:r0", f"{B}:r1", f"{B}:r1:p1", A]
    await store(kept_as_object(team, 10, B, "q=1", served_call_ref=f"{B}:r1"),
                *(kept_as_object(team, 5, ref, "q=1") for ref in refs[1:]),
                call(team, 5, call_ref="old", endpoint_id="serp.0", archive_key_hash="k"))
    await answers_on_file(team, "k")
    keep(bucket, team, *refs)
    plan, result = await erase(team, f"{B}:r1")
    assert plan.call_objects == [B, f"{B}:r1", f"{B}:r1:p1"] and plan.archive_key_ids == []
    assert result.call_object_deletes_open == 3 and len(bucket.objects) == 5
    assert set(await texts()) == {f"{B}:r0", A} and await keys_left() == ["k"]
    done = await call_object_worker.run(max_seconds=20)
    assert (done["deleted"], done["open"]["delete"]) == (3, 3)
    assert set(bucket.objects) == {call_name(team, f"{B}:r0"), call_name(team, A)}
    await minutes_pass(16)
    assert (await call_object_worker.run(max_seconds=20))["open"]["delete"] == 0


async def test_a_call_kept_as_an_object_does_not_keep_the_key_of_its_sibling(clients, team, bucket):
    await store(call(team, 5, call_ref=f"{B}:r0", endpoint_id="serp.0", archive_key_hash="k"),
                kept_as_object(team, 5, f"{B}:r1", "q=1"), call(team, 10, call_ref=B))
    await answers_on_file(team, "k")
    plan, _ = await erase(team, f"{B}:r0")
    assert (plan.other_calls_on_archive_keys, await keys_left()) == ([], [])


async def test_a_call_of_the_old_way_has_no_object_to_delete(clients, team, bucket):
    await store(call(team, 5, call_ref=A, archive_key_hash="k"))
    plan, result = await erase(team, A)
    assert (plan.call_objects, result.call_object_deletes_open, await pending()) == ([], 0, [])


@pytest.mark.parametrize("where", ["stored", "queued", "damaged"])
async def test_a_call_that_has_no_row_is_erased_by_its_own_reference(clients, team, bucket, where):
    """Its child has one, and is found around the moment that the frame names."""
    await store(kept_as_object(team, 5, f"{A}:r0", "q=1"), kept_as_object(team, 3 * HOUR, f"{A}:r9", "q=1"))
    keep(bucket, team, A)
    if where == "damaged":
        bucket.objects[call_name(team, A)] = (b"no frame", utcnow_naive())
    if where == "queued":
        async with session_maker() as db:
            await jobs.queue_put(db, org_id=team, call_ref=A, body=bucket.objects.popitem()[1][0], called_at=LINE)
            await db.commit()
    plan, _ = await erase(team, A)
    children = [] if where == "damaged" else [f"{A}:r0"]
    assert (plan.child_call_refs, plan.call_objects) == (children, [A, *children])
    assert (A, True) in await removals()
    await call_object_worker.run(max_seconds=20)
    assert call_name(team, A) not in bucket.objects
    assert {row.action for row in await pending()} == {"delete"}


async def test_a_reference_that_is_nowhere_is_not_found(clients, team, bucket):
    keep(bucket, team + 1, A)
    assert (await call_data_erasure.dry_run(team, [A])).errors == [f"call {A}: not found"]


async def test_nothing_is_erased_while_storage_does_not_answer(clients, team, bucket):
    async def fail(_):
        raise ObjectStoreError("upstream_error")
    bucket.during = fail
    await store(kept_as_object(team, 5, B, "q=1"))
    assert (await call_data_erasure.dry_run(team, [A, B])).errors == [call_data_erasure.OBJECTS_UNREADABLE]
    assert set(await texts()) == {B}


@needs_clickhouse
@pytest.mark.parametrize("asks", [True, False], ids=["with-the-setting", "without"])
async def test_a_call_that_only_clickhouse_has_is_erased_too(
        clients, team, ch, text_column, bucket, monkeypatch, asks):
    """Without the setting nobody can say how it is kept, so its object is asked to go all the same."""
    monkeypatch.setattr(get_settings(), "old_calls_request_text", asks)
    await store(kept_as_object(team, -60, A, "q=1"), kept_as_object(team, -70, f"{A}:r0", "q=1"),
                call(team, -60, call_ref=B))
    await copy(ch)
    before = (await call_data_erasure.dry_run(team, [A, B])).fingerprint
    await drop_old_calls()
    keep(bucket, team, A, f"{A}:r0", called_at=LINE - timedelta(minutes=1))
    plan, _ = await erase(team, A, B)
    # Without it, only the row that is gone could say that no key is this call's.
    assert (plan.fingerprint == before) is asks
    assert plan.call_objects == [A, f"{A}:r0"] + ([] if asks else [B])
    assert {(A, True), (f"{A}:r0", True)} <= set(await removals())
    await call_object_worker.run(max_seconds=20)
    assert bucket.objects == {}


async def test_no_connection_is_held_while_storage_is_asked(clients, team, bucket, connections_held_here):
    held = []

    async def during(_):
        held.append(connections_held_here())
    keep(bucket, team, A)
    bucket.during = during
    await erase(team, A)
    assert held == [0, 0] and call_objects.store() is bucket


async def in_flight(org: int, during, **fields) -> None:
    """Run `during` while an audit batch has asked about erasures and has not committed its row."""
    asked, go_on = asyncio.Event(), asyncio.Event()
    removed = call_removals.removed

    async def held(*args):
        found = await removed(*args)
        asked.set()
        await go_on.wait()
        return found
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(call_removals, "removed", held)
        audit.record_call(org_id=org, user_email="a", tool_name="x", method="GET", path="https://api.example.test/p?q=1",
                          status_code=200, telemetry=fields)
        await asyncio.wait_for(asked.wait(), 10)
        patch.undo()
        other = asyncio.create_task(during())
        await asyncio.sleep(0.5)
        waited = not other.done()
        go_on.set()
        await asyncio.gather(other, audit.drain())
    assert waited


def late(ref: str, **fields) -> dict:
    return {"call_ref": ref, "params_hash": "p", "archive_key_hash": "k", "archive_content_hash": "c",
            "error_request": "asked", "error_response": "said"} | fields


@on_postgres
@pytest.mark.parametrize("ref", [A, f"{A}:fallback"])
async def test_the_erasure_of_a_call_waits_for_the_audit_batch_in_flight(clients, team, bucket, ref):
    """The named call's own second row goes with it. A child that the dry run did not know is named."""
    await store(kept_as_object(team, 0, A, "q=1", created_at=utcnow_naive()))
    plan = await call_data_erasure.dry_run(team, [A])
    results = []

    async def during():
        results.append(await call_data_erasure.execute(team, [A], plan.fingerprint))
    await in_flight(team, during, **late(ref))
    if ref == A:
        assert results[0].errors == [] and await stored_of(team) == {
            (A, "https://api.example.com", None, None, None), (A, "https://api.example.test", None, None, None)}
        return
    assert "was recorded after the dry run" in results[0].errors[0] and await removals() == []
    await erase(team, A)
    assert {row[2:] for row in await stored_of(team)} == {(None, None, None)}


async def stored_of(org: int) -> set[tuple]:
    async with session_maker() as db:
        return {tuple(row) for row in (await db.execute(select(
            CallRecord.call_ref, CallRecord.path, CallRecord.params_hash, CallRecord.request_text,
            CallRecord.archive_key_hash).where(CallRecord.org_id == org))).all()}


@pytest.mark.parametrize("text", [None, "q=1"], ids=["old-way", "object"])
async def test_a_row_that_comes_after_the_erasure_of_its_call_or_parent_gets_the_same_rules(
        clients, team, bucket, text):
    """The child was uploaded, and looked after, before anyone erased its parent."""
    await store(kept_as_object(team, 0, A, "q=1", created_at=utcnow_naive()))
    child = f"{A}:fallback"
    keep(bucket, team, A, child)
    await erase(team, A)
    await call_object_worker.run(max_seconds=20)
    assert set(bucket.objects) == {call_name(team, child)}
    for ref in (A, child):
        audit.record_call(org_id=team, user_email="a", tool_name="x", method="GET", status_code=200,
                          path="https://api.example.test/p?q=1", called_at=utcnow_naive(),
                          telemetry=late(ref, **({} if text is None else {"request_text": text})))
    await audit.drain()
    async with session_maker() as db:
        rows = (await db.execute(select(
            CallRecord.path, CallRecord.params_hash, CallRecord.request_text, CallRecord.archive_key_hash,
            CallRecord.error_request, CallRecord.error_response).where(CallRecord.created_at > utcnow_naive() - timedelta(minutes=1))
            .order_by(CallRecord.id))).all()
    assert {tuple(row) for row in rows[-2:]} == {("https://api.example.test", None, None, None, "<erased>", "<erased>")}
    await call_object_worker.run(max_seconds=20)
    assert (bucket.objects == {}) is (text is not None)


@needs_clickhouse
async def test_the_row_here_says_how_a_call_is_kept_when_its_copy_cannot(clients, team, ch, text_column, bucket, monkeypatch):
    """Its hash leads to another call's answer to the same question, which stays."""
    monkeypatch.setattr(get_settings(), "old_calls_request_text", False)
    await store(kept_as_object(team, -60, A, "q=1", archive_key_hash="k"), call(team, -5000, call_ref=B, archive_key_hash="k"))
    await copy(ch)
    await answers_on_file(team, "k")
    plan, _ = await erase(team, A)
    assert (plan.call_objects, plan.archive_key_ids, await keys_left()) == ([A], [], ["k"])
