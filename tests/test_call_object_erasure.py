"""An erasure of named calls, or of all that a team has stored so far, where calls are kept as one object
each: with a row here, in ClickHouse only, or with none."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from treg import archive, audit, worker
from treg.application import call_data_erasure, call_object_erasure, call_object_worker, call_objects
from treg.call_frames import pack
from treg.config import get_settings
from treg.domain.governance import call_object_jobs as jobs, call_removals
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, call_name
from treg.models import CallObjectCutoff, CallRecord, Org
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
    await in_flight(team, during, **late(ref, request_text="q=1"))
    if ref == A:
        assert results[0].errors == [] and await stored_of(team) == {
            (A, "https://api.example.com", None, None, None), (A, "https://api.example.test", None, None, None)}
        return
    assert "was recorded after the dry run" in results[0].errors[0] and await removals() == []
    await erase(team, A)
    assert {row[2:] for row in await stored_of(team)} == {(None, None, None)}


async def test_a_child_recorded_after_the_last_look_is_named_though_its_parent_has_no_row_here(
        clients, team, bucket, monkeypatch):
    """Its object says when it began, and the look under the lock needs that too."""
    keep(bucket, team, A, called_at=utcnow_naive())
    child, real, looks = f"{A}:fallback", call_data_erasure._plan, []

    async def and_then_the_child(*args):
        plan = await real(*args)
        looks.append(plan)
        if len(looks) == 2:
            keep(bucket, team, child)
            await store(kept_as_object(team, 0, child, "q=2", created_at=utcnow_naive()))
        return plan
    monkeypatch.setattr(call_data_erasure, "_plan", and_then_the_child)
    plan = await call_data_erasure.dry_run(team, [A])
    assert plan.errors == [] and plan.child_call_refs == []
    result = await call_data_erasure.execute(team, [A], plan.fingerprint)
    assert "was recorded after the dry run" in " ".join(result.errors) and child in result.errors[0]
    await erase(team, A)
    await call_object_worker.run(max_seconds=20)
    assert bucket.objects == {} and await texts() == {}


async def stored_of(org: int) -> set[tuple]:
    async with session_maker() as db:
        return {tuple(row) for row in (await db.execute(select(
            CallRecord.call_ref, CallRecord.path, CallRecord.params_hash, CallRecord.request_text,
            CallRecord.archive_key_hash).where(CallRecord.org_id == org))).all()}


async def test_a_row_that_comes_after_the_erasure_of_its_call_or_parent_gets_the_same_rules(
        clients, team, bucket):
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
                          telemetry=late(ref, request_text="q=1"))
    await audit.drain()
    async with session_maker() as db:
        rows = (await db.execute(select(
            CallRecord.path, CallRecord.params_hash, CallRecord.request_text, CallRecord.archive_key_hash,
            CallRecord.error_request, CallRecord.error_response).where(CallRecord.created_at > utcnow_naive() - timedelta(minutes=1))
            .order_by(CallRecord.id))).all()
    assert {tuple(row) for row in rows[-2:]} == {("https://api.example.test", None, None, None, "<erased>", "<erased>")}
    await call_object_worker.run(max_seconds=20)
    assert bucket.objects == {}


@needs_clickhouse
async def test_the_row_here_says_how_a_call_is_kept_when_its_copy_cannot(clients, team, ch, text_column, bucket, monkeypatch):
    """Its hash leads to another call's answer to the same question, which stays."""
    monkeypatch.setattr(get_settings(), "old_calls_request_text", False)
    await store(kept_as_object(team, -60, A, "q=1", archive_key_hash="k"), call(team, -5000, call_ref=B, archive_key_hash="k"))
    await copy(ch)
    await answers_on_file(team, "k")
    plan, _ = await erase(team, A)
    assert (plan.call_objects, plan.archive_key_ids, await keys_left()) == ([A], [], ["k"])


# --- "erase what you stored of us", and the team stays --------------------------------------------


async def opt_out(org: int, out: bool = True) -> None:
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org).values(archive_opt_out_at=utcnow_naive() if out else None))
        await db.commit()


async def command(org: int, capsys, **args) -> tuple[int, dict]:
    status = await worker._admin_erase_archive(argparse.Namespace(org=org, **args))
    return status, json.loads(capsys.readouterr().out.splitlines()[-1])


async def shown(clients, ref: str) -> bool:
    return (await clients.get(f"/calls/{ref}/result")).json()["stored"]


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(call_object_erasure, "_CLEAR_BATCH", 2)
    monkeypatch.setattr(call_object_erasure, "_PAUSE_S", 0)


@pytest.mark.usefixtures("small_batches")
async def test_a_team_that_stays_loses_all_calls_so_far_and_no_later_one(clients, bucket, capsys):
    org = (await clients.get("/orgs")).json()[0]["org_id"]
    other = (await clients.post("/orgs", json={"name": "Other"})).json()["org_id"]
    now = utcnow_naive()
    answered = {"archive_content_hash": archive.content_hash(b"{}")}
    refs = [f"{n:032x}" for n in range(1, 8)]

    def made(org_id, ref, at, **fields):
        return kept_as_object(org_id, 0, ref, "q=1", **answered | {"created_at": at} | fields)

    await store(*(made(org, ref, now - timedelta(days=n)) for n, ref in enumerate(refs)), made(other, A, now),
                made(org, B, now, request_text=None))
    for ref in refs:
        bucket.objects[call_name(org, ref)] = (pack(frame(org, ref, answer=b"{}", called_at=now.isoformat())), now)
    keep(bucket, other, A)
    keep(bucket, org, "c" * 32)                # its row was shed
    async with session_maker() as db:
        await jobs.queue_put(db, org_id=org, call_ref="d" * 32, body=b"frame", called_at=now)
        await db.commit()
    assert await shown(clients, refs[0]) is True
    assert (await command(org, capsys))[0] == 1 and len(await texts()) == 8     # not opted out
    await opt_out(org)
    status, counted = await command(org, capsys, dry_run=True)
    assert (status, counted["call_objects"], len(await texts())) == (0, {"calls": 7}, 8)

    status, result = await command(org, capsys)
    assert (status, result["call_objects"]["calls"]) == (0, 7) and "still to be deleted" in str(result)
    assert set(await texts()) == {A} and await pending() == []
    assert sorted(await removals()) == [(ref, False) for ref in refs]
    assert await shown(clients, refs[0]) is False and len(bucket.objects) == 9

    await opt_out(org, False)
    later = utcnow_naive()
    await store(made(org, "e" * 32, later))
    bucket.objects[call_name(org, "e" * 32)] = (
        pack(frame(org, "e" * 32, answer=b"{}", called_at=later.isoformat())), later)
    done = await call_object_worker.run(max_seconds=20)
    assert (done["deleted"], done["open"]["teams"]) == (8, 1)
    assert set(bucket.objects) == {call_name(other, A), call_name(org, "e" * 32)}
    assert await shown(clients, "e" * 32) is True and set(await texts()) == {A, "e" * 32}


@on_postgres
async def test_the_erasure_of_a_team_waits_for_the_audit_batch_in_flight(clients, team, bucket, monkeypatch):
    """Its row is made before the cutoff, so the cutoff has to find it: at this very moment, not seconds ahead."""
    await opt_out(team)

    async def during():
        assert await call_object_erasure.erase_archive(team) == 1
    await in_flight(team, during, **late(A, request_text="q=1"))
    assert await texts() == {} and await removals() == [(A, False)]
    async with session_maker() as db:
        [cutoff] = (await db.execute(select(CallObjectCutoff))).scalars()
    assert cutoff.before < utcnow_naive()


@pytest.mark.parametrize("change", ["opted in", "opted in and out again"])
async def test_nothing_is_erased_when_the_team_opts_in_during_the_walk(clients, team, bucket, monkeypatch, change):
    await opt_out(team)
    await store(kept_as_object(team, 5, A, "q=1"))
    kept = call_object_erasure.kept

    async def then(org):
        found = await kept(org)
        await opt_out(org, False)
        await store(kept_as_object(org, 0, B, "q=2", created_at=utcnow_naive()))
        if "out" in change:
            await opt_out(org)
        return found
    monkeypatch.setattr(call_object_erasure, "kept", then)
    with pytest.raises(call_object_erasure.Refused, match="opted in again"):
        await call_object_erasure.erase_archive(team)
    assert set(await texts()) == {A, B} and await removals() == []
    async with session_maker() as db:
        assert (await db.execute(select(CallObjectCutoff))).first() is None


@needs_clickhouse
@pytest.mark.parametrize("storage", ["denied", "empty"])
@pytest.mark.parametrize("asks", [False, True], ids=["setting-off", "setting-on"])
async def test_the_calls_of_today_are_erased_as_before(
        clients, team, ch, text_column, bucket, monkeypatch, capsys, storage, asks):
    """No call is kept as an object, no worker runs, and storage may not let anyone ask: neither command asks,
    and neither is refused."""
    asked = []

    async def denied(step):
        asked.append(step)
        if storage == "denied":
            raise ObjectStoreError("permission_denied")
    bucket.during = denied
    monkeypatch.setattr(get_settings(), "old_calls_request_text", asks)
    await store(call(team, -60, call_ref=A, archive_key_hash="k"), call(team, -61, call_ref=f"{A}:r0", archive_key_hash="k2"))
    await copy(ch)
    await drop_old_calls()
    await store(call(team, 5, call_ref=B, archive_key_hash="k3"))
    await answers_on_file(team, "k", "k2", "k3")
    plan, _ = await erase(team, A, B)
    assert plan.child_call_refs == [f"{A}:r0"] and await keys_left() == []
    assert {(A, True), (B, True)} <= set(await removals())
    await opt_out(team)
    for args in ({"dry_run": True}, {}):
        status, result = await command(team, capsys, **args)
        assert (status, result["call_objects"]["calls"], "not_asked" in result["call_objects"]) == (0, 0, not asks)
    assert asked == []


async def test_a_run_that_breaks_off_hides_everything_and_can_be_started_again(
        clients, bucket, monkeypatch, small_batches):
    org = (await clients.get("/orgs")).json()[0]["org_id"]
    await opt_out(org)
    now, refs = utcnow_naive(), [f"{n:032x}" for n in range(1, 6)]
    await store(*(kept_as_object(org, 0, ref, "q=1", created_at=now) for ref in refs))
    for ref in refs:
        bucket.objects[call_name(org, ref)] = (pack(frame(org, ref, answer=b"{}", called_at=now.isoformat())), now)

    def stop(_):
        raise RuntimeError
    with pytest.raises(RuntimeError):
        await call_object_erasure.erase_archive(org, progress=stop)
    assert len(await texts()) == 3 and not any([await shown(clients, ref) for ref in refs])
    assert await call_object_erasure.erase_archive(org) == 3 and await texts() == {}


async def test_a_registry_with_no_bucket_and_no_such_call_is_left_alone(clients, team, capsys):
    await opt_out(team)
    status, result = await command(team, capsys)
    assert status == 0 and "call_objects" not in result
    async with session_maker() as db:
        assert (await db.execute(select(CallObjectCutoff))).first() is None
    await store(kept_as_object(team, 5, A, "q=1"))
    for args in ({}, {"dry_run": True}):
        status, result = await command(team, capsys, **args)
        assert status == 1 and "no bucket is configured" in result["error"]
    assert set(await texts()) == {A}


@needs_clickhouse
@pytest.mark.usefixtures("small_batches")
async def test_calls_that_only_clickhouse_has_are_listed_too(
        clients, team, ch, text_column, bucket, monkeypatch, capsys):
    await store(kept_as_object(team, -60, A, "q=1"), kept_as_object(team, -50, B, ""), call(team, -40, call_ref="old"),
                kept_as_object(team, 5, "c" * 32, "q=1"))
    await copy(ch)
    await drop_old_calls()
    await opt_out(team)
    monkeypatch.setattr(call_object_erasure, "LISTED_MAX", 2)
    status, result = await command(team, capsys)
    assert status == 1 and "over 2 calls would join the 0 removals" in result["error"]
    monkeypatch.setattr(get_settings(), "old_calls_request_text", False)
    status, result = await command(team, capsys)
    assert status == 1 and "TREG_OLD_CALLS_REQUEST_TEXT" in result["error"]
    assert (set(await texts()), await removals()) == ({"c" * 32}, [])
    monkeypatch.setattr(get_settings(), "old_calls_request_text", True)
    monkeypatch.setattr(call_object_erasure, "LISTED_MAX", 3)
    assert (await command(team, capsys))[1]["call_objects"]["calls"] == 3
    assert sorted(await removals()) == [(ref, False) for ref in (A, B, "c" * 32)]


async def test_rows_that_share_a_reference_do_not_hide_the_calls_after_them(clients, team, bucket, monkeypatch):
    """The limit is one of calls: rows cut off before they are counted as calls would be missed unseen."""
    monkeypatch.setattr(call_object_erasure, "LISTED_MAX", 3)
    monkeypatch.setattr(call_object_erasure.old_calls, "line", lambda: utcnow_naive() - timedelta(days=3650))
    monkeypatch.setattr(get_settings(), "old_calls_request_text", True)
    await store(*(kept_as_object(team, HOUR, A, "q=1") for _ in range(5)), kept_as_object(team, HOUR, B, "q=2"))
    assert await call_object_erasure.kept(team) == sorted([A, B])


async def test_a_cut_answer_of_clickhouse_is_refused_though_an_erasure_shortens_it(clients, team, bucket, monkeypatch):
    monkeypatch.setattr(call_object_erasure, "LISTED_MAX", 3)
    monkeypatch.setattr(call_object_erasure.old_calls, "line", lambda: utcnow_naive() + timedelta(days=1))
    monkeypatch.setattr(get_settings(), "old_calls_request_text", True)

    async def full(*_, limit, **__):
        async with session_maker() as db:       # one of them is erased by name meanwhile
            await call_removals.record_calls(db, team, unlinked=[f"{0:032x}"], trimmed=[])
            await db.commit()
        return {f"{n:032x}" for n in range(limit)}
    monkeypatch.setattr(call_object_erasure.old_calls, "kept_as_objects", full)
    with pytest.raises(call_object_erasure.Refused, match="over 3 calls"):
        await call_object_erasure.kept(team)


async def test_nothing_is_changed_while_clickhouse_cannot_be_read(
        clients, team, failing, bucket, monkeypatch, capsys):
    async def at_once(_):
        pass
    monkeypatch.setattr(call_data_erasure, "asyncio", SimpleNamespace(sleep=at_once))
    monkeypatch.setattr(get_settings(), "old_calls_request_text", True)
    await opt_out(team)
    await store(kept_as_object(team, HOUR, A, "q=1"))
    status, result = await command(team, capsys)
    assert (status, result["error"]) == (1, call_data_erasure.OLD_CALLS_UNREADABLE)
    assert (set(await texts()), await removals()) == ({A}, [])


@on_postgres
@needs_clickhouse
async def test_two_teams_are_not_erased_at_once_where_removals_are_counted(clients, team, ch, text_column, bucket, monkeypatch):
    await opt_out(team)
    await store(kept_as_object(team, 5, A, "q=1"))
    clear, second = call_object_erasure._clear, []

    async def meanwhile(*args):
        with pytest.raises(call_object_erasure.Refused, match="another team") as refused:
            await call_object_erasure.erase_archive(team)
        second.append(refused)
        await clear(*args)
    monkeypatch.setattr(call_object_erasure, "_clear", meanwhile)
    assert await call_object_erasure.erase_archive(team) == 1 and len(second) == 1
    monkeypatch.setattr(call_object_erasure, "_clear", clear)
    assert await call_object_erasure.erase_archive(team) == 0


async def test_a_run_that_broke_off_is_finished_though_the_team_opted_in_again(clients, team, bucket, capsys, monkeypatch):
    """Up to its cutoff only: a call made since belongs to the team that is back."""
    await opt_out(team)
    await store(kept_as_object(team, 5, A, "q=1"))
    keep(bucket, team, A)
    clear = call_object_erasure._clear

    async def breaks(*_):
        raise RuntimeError("gone")
    monkeypatch.setattr(call_object_erasure, "_clear", breaks)
    with pytest.raises(RuntimeError):
        await call_object_erasure.erase_archive(team)
    monkeypatch.setattr(call_object_erasure, "_clear", clear)
    await opt_out(team, False)
    await store(kept_as_object(team, 0, B, "q=2", created_at=utcnow_naive()))
    keep(bucket, team, B, called_at=utcnow_naive())
    for finished in (True, False):
        status, result = await command(team, capsys)
        assert status == 1 and "opt it out first" in result["error"]
        assert ("1 calls that an earlier run had left" in result["error"]) is finished
        assert set(await texts()) == {B} and await removals() == [(A, False)]
    await call_object_worker.run(max_seconds=20)
    assert set(bucket.objects) == {call_name(team, B)}
