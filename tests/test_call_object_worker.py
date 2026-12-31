"""The worker that uploads and deletes call objects, against erasures that come at a bad moment."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from treg import worker
from treg.application import call_object_erasure, call_object_worker, call_objects, evidence_retention
from treg.call_frames import Body, Frame, pack
from treg.domain.governance import call_object_cutoffs, call_object_jobs as jobs, teams
from treg.infra.db import session_maker
from treg.infra.object_store import CallObject, ObjectStoreError, call_name
from treg.models import CallObjectCutoff, CallObjectPending, CallRecord, CallRecordRemoval, Org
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

    async def list_calls(self, org_id, *, after=None):
        await self._during("list")
        for name, (body, at) in sorted(self.objects.items()):
            if name.startswith(f"calls/{org_id}/") and name > (after or ""):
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
    assert await run() == {"uploaded": 20, "deleted": 0, "failed": 0, "unreadable": 0,
                           "open": {"put": 0, "delete": 0, "parked": 0, "bytes": 0, "teams": 0}}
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
    assert listed == [REF, REF]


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
    left = (await run())["open"]
    assert left.pop("bytes") > 0 and left == {"put": 0, "delete": 0, "parked": 1, "teams": 0}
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


# --- a whole team ---------------------------------------------------------------------------------


async def delete_team(org_id: int):
    async with session_maker() as db:
        await teams.cascade_delete_org(await db.get(Org, org_id), db)
        await db.commit()


async def cutoff() -> CallObjectCutoff:
    async with session_maker() as db:
        return (await db.execute(select(CallObjectCutoff))).scalar_one()


async def time_passes(minutes: int):
    """For the team's cutoff, and for the objects stored so far."""
    row, by = await cutoff(), timedelta(minutes=minutes)
    await do(lambda db: db.execute(update(CallObjectCutoff).values(
        before=row.before - by, again_at=row.again_at - by, due_at=row.due_at and row.due_at - by)))


async def test_a_deleted_team_leaves_no_object_and_no_queue(clients, org, bucket):
    other = (await clients.post("/orgs", json={"name": "Other"})).json()["org_id"]
    for org_id in (org, other, int(f"{org}0")):
        bucket.objects[call_name(org_id, REF)] = (frame(org_id, REF), utcnow_naive())
    await put(org, "b" * 32)
    await erase(org, "c" * 32)
    await put(other, "b" * 32)
    await delete_team(org)
    assert [row.org_id for row in await pending()] == [other]
    result = await run()
    assert (result["deleted"], result["open"]["teams"]) == (1, 1)
    assert set(bucket.objects) == {call_name(other, REF), call_name(int(f"{org}0"), REF), call_name(other, "b" * 32)}
    bucket.objects[call_name(org, "d" * 32)] = (
        frame(org, "d" * 32, utcnow_naive() - timedelta(minutes=17)), utcnow_naive() - timedelta(minutes=11))
    await time_passes(16)
    result = await run()
    assert (result["deleted"], result["open"]["teams"]) == (1, 0)


async def test_an_upload_under_way_while_its_team_is_deleted_goes_too(org, bucket):
    await put(org)

    async def during(step):
        if step == "create":
            bucket.during = None
            await delete_team(org)
    bucket.during = during
    await run()
    assert bucket.objects == {}


@pytest.mark.parametrize("there", [True, False])
async def test_an_object_goes_by_when_its_call_began_whether_or_not_the_team_is_there(org, bucket, there):
    """SQLite gives the last id again. Only what the first team's calls left goes, however late it landed."""
    org = org if there else org + 1000
    at = utcnow_naive()
    await do(call_object_cutoffs.erase_before, org, at, again_at=at + timedelta(minutes=15))
    for ref, began, stored in (("a", -5, -4), ("b", -1, 1), ("c", 1, 2), ("d", 20, 21)):
        body = frame(org, ref * 32, at + timedelta(minutes=began))
        bucket.objects[call_name(org, ref * 32)] = (body, at + timedelta(minutes=stored))
    bucket.objects[call_name(org, "e" * 32)] = (b"no frame", at + timedelta(minutes=1))
    # Stored in the second of the cutoff, by a clock that knows seconds only.
    bucket.objects[call_name(org, "f" * 32)] = (frame(org, "f" * 32, at), at - timedelta(milliseconds=500))
    result = await run()
    assert (result["deleted"], result["unreadable"]) == (2, 1)
    assert {name[-1] for name in bucket.objects} == {"c", "d", "e", "f"}


async def test_a_teams_objects_are_tried_again_after_a_failure_and_go_on_after_the_time_is_over(org, bucket, monkeypatch):
    for n in range(1, 41):
        bucket.objects[call_name(org, f"{n:032x}")] = (b"frame", utcnow_naive() - timedelta(hours=1))
    await delete_team(org)

    async def fail(_):
        raise ObjectStoreError("upstream_error")
    bucket.during = fail
    result = await run()
    assert (result["failed"], result["deleted"], result["open"]["teams"]) == (1, 0, 1)
    assert (await run())["failed"] == 0        # not at once
    await time_passes(10)
    clock = iter(range(1000))

    async def slow(_):
        next(clock)
    bucket.during = slow
    monkeypatch.setattr(call_object_erasure, "_over", lambda deadline: next(clock) > 20)
    result = await run()
    assert 0 < result["deleted"] < 40 and result["open"]["teams"] == 1
    assert (await cutoff()).due_at <= utcnow_naive()
    monkeypatch.undo()
    await run()
    assert bucket.objects == {}


async def test_a_queue_that_never_empties_leaves_time_for_a_teams_erasure(clients, org, bucket, monkeypatch):
    other = (await clients.post("/orgs", json={"name": "Other"})).json()["org_id"]
    bucket.objects[call_name(org, REF)] = (frame(org), utcnow_naive() - timedelta(hours=1))
    await do(call_object_cutoffs.erase_before, org, utcnow_naive(), again_at=utcnow_naive())
    clock, refs = [0.0], iter(f"{n:032x}" for n in range(1, 1000))
    await put(other, next(refs))

    async def another(step):
        if step == "create":        # each upload takes a second, and one more is waiting after it
            clock[0] += 1
            await put(other, next(refs))
    bucket.during = another
    monkeypatch.setattr(call_object_worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    result = await run()
    assert call_name(org, REF) not in bucket.objects
    assert result["uploaded"] == 20 and result["open"]["put"] == 1      # and the queue gets the rest of the time


async def test_a_pass_goes_on_where_it_ended_and_another_team_has_its_turn(clients, org, bucket, monkeypatch):
    """What a pass keeps stays in the listing: from the start each time it would never get past it."""
    other = (await clients.post("/orgs", json={"name": "Other"})).json()["org_id"]
    at = utcnow_naive()
    refs = [f"{n:032x}" for n in range(1, 49)]
    for ref in refs[:40]:
        bucket.objects[call_name(org, ref)] = (frame(org, ref, at + timedelta(seconds=1)), at + timedelta(seconds=1))
    for ref in refs[40:]:
        bucket.objects[call_name(org, ref)] = (frame(org, ref), at - timedelta(hours=1))
    bucket.objects[call_name(other, REF)] = (frame(other), at - timedelta(hours=1))
    for org_id in (org, other):
        await do(call_object_cutoffs.erase_before, org_id, at, again_at=at)
    ends = iter([True, False, True, True, False])      # the first run ends in the first team's first group
    clock = [0.0]

    def over(deadline):
        if next(ends, False):
            clock[0] += 100
            return True
        return False
    monkeypatch.setattr(call_object_erasure, "_over", over)
    monkeypatch.setattr(call_object_worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert (await run())["open"]["teams"] == 2
    async with session_maker() as db:
        due = await call_object_cutoffs.due(db)
    assert [team.org_id for team in due] == [other, org]
    assert (due[1].position, due[1].pass_began_at is None) == (call_name(org, refs[15]), False)
    result = await run()                               # the other team is whole, and this one goes on
    assert call_name(other, REF) not in bucket.objects and result["open"]["teams"] >= 1
    for _ in range(4):
        result = await run()
    assert result["open"]["teams"] == 0
    assert set(bucket.objects) == {call_name(org, ref) for ref in refs[:40]}


async def test_the_last_pass_is_one_that_began_late_enough_over_all_its_parts(org, bucket):
    at = utcnow_naive()
    await do(call_object_cutoffs.erase_before, org, at - timedelta(hours=1), again_at=at)
    async with session_maker() as db:
        [team] = await call_object_cutoffs.due(db)
    await do(call_object_cutoffs.set_aside, team, position=call_name(org, "b" * 32), began_at=at - timedelta(minutes=5), due_at=at)
    bucket.objects[call_name(org, "a" * 32)] = (frame(org, "a" * 32), at - timedelta(hours=2))   # behind the first part
    result = await run()
    assert (result["deleted"], result["open"]["teams"]) == (0, 1)
    result = await run()
    assert (result["deleted"], result["open"]["teams"]) == (1, 0)


async def test_a_queued_frame_that_cannot_be_read_is_parked_and_not_uploaded(org, bucket):
    await put(org, body=b"no frame")
    assert (await run())["open"]["parked"] == 1 and bucket.objects == {}
    assert [row.failed for row in await pending()] == ["unreadable"]


@pytest.mark.parametrize("breaks", ["job", "team"])
async def test_a_database_error_costs_one_job_or_team_and_not_the_run(clients, org, bucket, monkeypatch, breaks):
    other = (await clients.post("/orgs", json={"name": "Other"})).json()["org_id"]
    for team in (org, other):
        bucket.objects[call_name(team, REF)] = (frame(team), utcnow_naive() - timedelta(hours=1))
        await erase(team) if breaks == "job" else await do(
            call_object_cutoffs.erase_before, team, utcnow_naive(), again_at=utcnow_naive())
    module, name = (jobs, "finish") if breaks == "job" else (call_object_cutoffs, "finish")
    real = getattr(module, name)

    async def finish(db, work, **more):
        if work.org_id == org:
            raise OperationalError("SELECT 1", {}, Exception("gone"))
        return await real(db, work, **more)
    monkeypatch.setattr(module, name, finish)
    result = await run()
    assert result["failed"] == 1 and call_name(other, REF) not in bucket.objects
    monkeypatch.setattr(module, name, real)
    await minutes_pass(16)
    assert (await run())["failed"] == 0
    assert bucket.objects == {} and await pending() == []
