"""The comparison of one endpoint's calls with their objects."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta

import pytest
from sqlalchemy import update

from treg import archive, audit, worker
from treg.application import call_object_check, call_object_writer as writer
from treg.call_frames import pack
from treg.domain.governance import call_object_jobs as jobs, call_removals
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, call_name
from treg.models import CallObjectPending, CallRecord
from treg.timeutil import utcnow_naive
from test_call_object_writer import EP, MARKER, REF, bucket, fresh, record, team  # noqa: F401
from test_call_objects import frame, no_bucket  # noqa: F401

HASHES = {"archive_key_hash": "k", "archive_content_hash": archive.content_hash(b'{"name":"kept in an object"}')}


async def kept(n: int, **fields) -> str:
    text = record(n, **fields)
    write_row(n, request_text=text)
    return f"{REF}:r{n}"


def write_row(n: int, **telemetry) -> None:
    audit.record_call(org_id=1, user_email="a", tool_name="x", method="POST", path="/", status_code=200,
                      called_at=utcnow_naive(), telemetry={"call_ref": f"{REF}:r{n}", "endpoint_id": EP, **HASHES} | telemetry)


async def written() -> None:
    await audit.drain()
    await writer.drain()


async def check(capsys, *, since=None, limit=1000) -> tuple[int, dict]:
    status = await worker._archive_check_call_objects(argparse.Namespace(
        endpoint=EP, since=since, until=utcnow_naive() + timedelta(minutes=1), limit=limit))
    out = capsys.readouterr().out
    assert MARKER not in out and REF not in out
    return status, json.loads(out.splitlines()[-1])


async def test_every_kind_of_call_is_counted_as_what_it_is(team, bucket, capsys, monkeypatch):
    monkeypatch.setattr(call_object_check, "_PAGE", 3)
    refs = [await kept(n) for n in range(7)]
    monkeypatch.setattr(archive, "keeps_body", lambda *_: False)
    await kept(7)
    write_row(8)                                        # in the archive's tables
    write_row(9, archive_key_hash=None, archive_content_hash=None)
    write_row(10, endpoint_id="another.endpoint", request_text="")
    await written()
    status, found = await check(capsys)
    assert (status, {key: n for key, n in found.items() if n}.keys() - {"endpoint", "since", "until"}) == (
        0, {"ok", "answer_left_out", "tables", "not_kept"})
    assert [found[key] for key in ("ok", "answer_left_out", "tables", "not_kept")] == [8, 1, 1, 1]
    async with session_maker() as db:
        await jobs.queue_put(db, org_id=1, call_ref=refs[0], body=bucket.objects.pop(call_name(1, refs[0]))[0],
                             called_at=utcnow_naive())
        await call_removals.record_calls(db, 1, unlinked=[refs[1]], trimmed=[])
        await db.execute(update(CallRecord).where(CallRecord.call_ref == refs[2]).values(archive_content_hash="other"))
        await db.commit()
    for ref in (refs[1], refs[3]):
        del bucket.objects[call_name(1, ref)]
    bucket.objects[call_name(1, refs[4])] = (b"no frame", utcnow_naive())
    bucket.objects[call_name(1, refs[5])] = (pack(frame(1, refs[5])), utcnow_naive())      # whole, of another question
    status, found = await check(capsys)
    counted = {key: found[key] for key in ("ok", "queued", "erased", "missing", "unreadable", "differs", "failed", "tables")}
    assert (status, counted) == (1, {"ok": 2, "queued": 1, "erased": 1, "missing": 1, "unreadable": 1, "differs": 2,
                                     "failed": 4, "tables": 1})


async def test_a_clean_range_succeeds_and_the_limit_and_the_range_hold(team, bucket, capsys):
    for n in range(5):
        await kept(n)
    await written()
    status, found = await check(capsys)
    assert (status, found["ok"], found["failed"]) == (0, 5, 0)
    assert (await check(capsys, limit=2))[1]["ok"] == 2
    assert (await check(capsys, since=utcnow_naive()))[1]["ok"] == 0
    assert worker._utc_moment("2026-01-01T02:00:00+02:00") == worker._utc_moment("2026-01-01T00:00:00")


async def test_a_range_without_a_call_is_no_success(team, bucket, capsys):
    status, found = await check(capsys)
    assert (status, found["failed"]) == (1, 0) and "no call" in found["error"]


async def test_a_parked_upload_is_a_failure_and_a_shed_call_counts_as_in_the_tables(team, bucket, capsys, monkeypatch):
    ref = await kept(0)
    monkeypatch.setattr(writer, "MAX_WAITING", 0)
    await kept(1)
    await written()
    async with session_maker() as db:
        await jobs.queue_put(db, org_id=1, call_ref=ref, body=bucket.objects.pop(call_name(1, ref))[0],
                             called_at=utcnow_naive())
        await db.execute(update(CallObjectPending).values(due_at=None, failed="conflict"))
        await db.commit()
    status, found = await check(capsys)
    assert (status, found["parked"], found["queued"], found["tables"], found["failed"]) == (1, 1, 0, 1, 1)


async def test_an_object_that_arrives_between_the_two_looks_is_there(team, bucket, capsys):
    ref = await kept(0)
    await written()
    name = call_name(1, ref)
    there = bucket.objects.pop(name)

    async def during(step):
        if step == "get":
            bucket.during = put_back

    async def put_back(step):
        bucket.objects[name] = there
    bucket.during = during
    assert (await check(capsys))[1]["ok"] == 1


@pytest.mark.parametrize("storage", ["down", "none"])
async def test_storage_that_cannot_be_asked_is_a_failure(team, bucket, capsys, monkeypatch, storage):
    await kept(0)
    await written()
    if storage == "none":
        monkeypatch.setattr("treg.application.call_objects.store", lambda **_: None)
        status, found = await check(capsys)
        assert status == 1 and "no bucket" in found["error"]
        return

    async def fail(_):
        raise ObjectStoreError("permission_denied")
    bucket.during = fail
    status, found = await check(capsys)
    assert (status, found["unreachable"]) == (1, 1)
