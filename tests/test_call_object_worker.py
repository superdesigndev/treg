"""The worker that uploads and deletes call objects, against erasures that come at a bad moment."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from treg import worker
from treg.application import call_object_worker, call_objects, evidence_retention
from treg.call_frames import Body, Frame, pack
from treg.domain.governance import call_object_cutoffs, call_object_jobs as jobs
from treg.infra.db import session_maker
from treg.infra.object_store import CallObject, ObjectStoreError, call_name
from treg.models import CallObjectPending, CallRecord, CallRecordRemoval
from treg.timeutil import utcnow_naive
from test_call_objects import no_bucket  # noqa: F401

REF = "0123456789abcdef0123456789abcdef"


class Bucket:
    """Object storage with a hook that runs in the middle of each write or delete."""

    def __init__(self):
        self.objects: dict[str, tuple[bytes, object]] = {}
        self.during = None

    async def _during(self, step: str) -> None:
        if self.during is not None:
            await self.during(step)

    async def create_call(self, name, body):
        await self._during("create")
        if self.objects.setdefault(name, (body, utcnow_naive()))[0] != body:
            raise ObjectStoreError("conflict")

    async def get_call(self, name):
        await self._during("get")
        return self.objects.get(name, (None,))[0]

    async def delete_call(self, name):
        await self._during("delete")
        self.objects.pop(name, None)

    async def list_calls(self, org_id):
        for name, (body, at) in list(self.objects.items()):
            if name.startswith(f"calls/{org_id}/"):
                yield CallObject(name, len(body), at)


@pytest.fixture
def bucket():
    call_objects.use_store(made := Bucket())
    yield made
    call_objects.use_store(None)


@pytest.fixture
async def org(clients) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def do(step, *args, **kwargs):
    async with session_maker() as db:
        result = await step(db, *args, **kwargs)
        await db.commit()
        return result


def frame(org_id: int, ref: str = REF, called_at=None) -> bytes:
    return pack(Frame(org_id, ref, {"called_at": (called_at or utcnow_naive()).isoformat()}, Body.kept(b""), Body.kept(b"{}")))


async def put(org_id: int, ref: str = REF, body: bytes | None = None):
    now = utcnow_naive()
    assert await do(jobs.queue_put, org_id=org_id, call_ref=ref, body=body or frame(org_id, ref), called_at=now) == "queued"


async def erase(org_id: int, ref: str = REF):
    await do(evidence_retention.erase_for_calls, org_id, evidence=[], unlink=[ref], trim=[ref])
    await do(jobs.queue_deletes, org_id=org_id, call_refs=[ref],
             again_at=utcnow_naive() + jobs.DELETE_AGAIN_AFTER)


async def pending() -> list[CallObjectPending]:
    async with session_maker() as db:
        return list((await db.execute(select(CallObjectPending).order_by(CallObjectPending.id))).scalars())


async def minutes_pass(minutes: int):
    for row in await pending():
        await do(lambda db, row=row: db.execute(update(CallObjectPending).where(CallObjectPending.id == row.id).values(
            due_at=row.due_at and row.due_at - timedelta(minutes=minutes),
            again_at=row.again_at and row.again_at - timedelta(minutes=minutes))))


async def run() -> dict:
    return await call_object_worker.run(max_seconds=20)


async def test_uploads_and_deletes_are_done_and_nothing_is_left(org, bucket):
    refs = [f"{n:032x}" for n in range(1, 21)]
    for ref in refs:
        await put(org, ref)
    assert await run() == {"uploaded": 20, "deleted": 0, "failed": 0, "open": {"put": 0, "delete": 0, "parked": 0}}
    assert set(bucket.objects) == {call_name(org, ref) for ref in refs}
    await erase(org, refs[0])
    result = await run()
    assert (result["deleted"], result["open"]["delete"]) == (1, 1)     # once more in a while
    assert call_name(org, refs[0]) not in bucket.objects and len(bucket.objects) == 19
    await minutes_pass(16)
    assert (await run())["open"]["delete"] == 0


@pytest.mark.parametrize("how", ["erased", "erased, whole delete done", "parent erased", "cutoff"])
async def test_an_erasure_during_the_upload_leaves_no_object(org, bucket, how):
    ref = f"{REF}:r0" if how == "parent erased" else REF
    await put(org, ref)

    async def during(step):
        if step != "create":
            return
        bucket.during = None
        if how == "cutoff":
            at = utcnow_naive() + timedelta(seconds=1)
            await do(call_object_cutoffs.erase_before, org, at, again_at=at)
        elif how == "parent erased":
            await do(evidence_retention.erase_for_calls, org, evidence=[], unlink=[REF], trim=[REF])
        else:
            await erase(org)
            if "done" in how:
                await do(lambda db: db.execute(CallObjectPending.__table__.delete()))
    bucket.during = during
    await run()
    assert bucket.objects == {}
    assert [row.action for row in await pending()] == ["delete"]


async def test_an_erased_call_that_was_still_queued_is_never_uploaded(org, bucket):
    await put(org)
    await do(evidence_retention.erase_for_calls, org, evidence=[], unlink=[REF], trim=[REF])
    steps = []

    async def during(step):
        steps.append(step)
    bucket.during = during
    assert (await run())["uploaded"] == 0
    assert steps == ["delete"]


async def test_an_upload_that_lands_after_the_first_delete_goes_with_the_second(org, bucket):
    await erase(org)
    await run()
    bucket.objects[call_name(org, REF)] = (frame(org), utcnow_naive())
    assert (await run())["deleted"] == 0
    await minutes_pass(16)
    assert (await run())["deleted"] == 1 and bucket.objects == {}


async def test_a_delete_clears_a_row_that_was_written_while_the_erasure_committed(org, bucket):
    await erase(org)
    asked = "https://api.example.test/p?q=1"
    async with session_maker() as db:
        for ref, org_id, text in ((REF, org, "q=1"), (REF, org, None), (REF, org + 1, "q=1"), ("b" * 32, org, "q=1")):
            db.add(CallRecord(org_id=org_id, user_email="a", tool_name="x", method="GET", path=asked, status_code=200,
                              call_ref=ref, request_text=text, archive_key_hash="k", params_hash="p", error_request="e"))
        await db.commit()
    await run()
    async with session_maker() as db:
        rows = (await db.execute(select(
            CallRecord.org_id, CallRecord.call_ref, CallRecord.request_text, CallRecord.archive_key_hash, CallRecord.path,
            CallRecord.params_hash, CallRecord.error_request).order_by(CallRecord.id))).all()
        listed = (await db.execute(select(CallRecordRemoval.call_ref))).scalars().all()
    gone, kept = (None, None, "https://api.example.test", None, "<erased>"), ("q=1", "k", asked, "p", "e")
    assert [tuple(row) for row in rows] == [(org, REF, *gone)] * 2 + [(org + 1, REF, *kept), (org, "b" * 32, *kept)]
    assert listed == [REF]


@pytest.mark.parametrize("step", ["create", "delete"])
async def test_a_failure_waits_longer_each_time_and_keeps_the_job(org, bucket, step):
    await (put if step == "create" else erase)(org)

    async def fail(_):
        raise TimeoutError
    bucket.during = fail
    waits = []
    for _ in range(3):
        assert (await run())["failed"] == 1
        [row] = await pending()
        waits.append((row.due_at - utcnow_naive()).total_seconds())
        await minutes_pass(5)
    assert [round(w / 10) for w in waits] == [3, 6, 12]
    bucket.during = None
    result = await run()
    assert result["uploaded" if step == "create" else "deleted"] == 1


async def test_another_frame_under_the_name_is_parked_and_stays_readable(org, bucket):
    bucket.objects[call_name(org, REF)] = (b"other", utcnow_naive())
    await put(org)
    assert (await run())["open"] == {"put": 0, "delete": 0, "parked": 1}
    [row] = await pending()
    assert (row.failed, bucket.objects[call_name(org, REF)][0]) == ("conflict", b"other") and row.body
    assert (await run())["failed"] == 0


async def test_a_reference_that_can_name_no_object_is_parked(org, bucket):
    await erase(org, "not a reference")
    assert (await run())["open"]["parked"] == 1


async def test_no_database_connection_is_held_during_storage(org, bucket, connections_held_here):
    held = []

    async def during(_):
        held.append(connections_held_here())
    bucket.during = during
    await put(org)
    await erase(org, "b" * 32)
    await run()
    assert held == [0, 0]


async def test_without_a_bucket_open_work_is_an_error(org, capsys):
    args = argparse.Namespace(max_seconds=5)
    assert await worker._archive_call_objects(args) == 0
    await erase(org)
    assert await worker._archive_call_objects(args) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["open"]["delete"] == 1
    assert len(await pending()) == 1


async def test_a_queued_frame_that_cannot_be_read_is_parked_and_not_uploaded(org, bucket):
    await put(org, body=b"no frame")
    assert (await run())["open"]["parked"] == 1 and bucket.objects == {}
    assert [row.failed for row in await pending()] == ["unreadable"]
