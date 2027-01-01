"""Uploads and deletes of call objects that are still to do. Each step is its own transaction, as it
is for a worker that uploads or deletes between them."""

from __future__ import annotations

import asyncio
import traceback
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from treg.domain.governance import call_object_jobs as jobs
from treg.infra.db import session_maker
from treg.models import CallObjectPending
from treg.timeutil import utcnow_naive

pytestmark = pytest.mark.usefixtures("clients")

REF = "0123456789abcdef" * 2
LEASE = timedelta(minutes=5)


async def _do(step, *args, **kwargs):
    async with session_maker() as db:
        result = await step(db, *args, **kwargs)
        await db.commit()
        return result


async def _put(body: bytes = b"frame", ref: str = REF, org_id: int = 7):
    return await _do(jobs.queue_put, org_id=org_id, call_ref=ref, body=body, called_at=utcnow_naive())


async def _delete(*refs: str, org_id: int = 7, again_at=None):
    await _do(jobs.queue_deletes, org_id=org_id, call_refs=refs or (REF,), again_at=again_at)


async def _claim(limit: int = 10):
    return await _do(jobs.claim, limit=limit, lease=LEASE)


async def _later(minutes: int):
    """That many minutes pass: every time in the queue comes nearer."""
    async def move(db):
        for row in (await db.execute(select(CallObjectPending))).scalars():
            row.due_at -= timedelta(minutes=minutes)
            row.again_at = row.again_at and row.again_at - timedelta(minutes=minutes)
    await _do(move)


def _in(minutes: int):
    return utcnow_naive() + timedelta(minutes=minutes)


async def _delete_done() -> None:
    [job] = await _claim()
    assert job.action == "delete" and await _do(jobs.finish, job) is True


async def _make_due():
    async def move(db):
        await db.execute(update(CallObjectPending).where(CallObjectPending.due_at.is_not(None))
                         .values(due_at=utcnow_naive() - timedelta(seconds=1)))
    await _do(move)


async def _frame(ref: str = REF, org_id: int = 7):
    there = await _do(jobs.queued, org_id, ref)
    return there and there.body


async def _count() -> int:
    async with session_maker() as db:
        return (await db.execute(select(func.count()).select_from(CallObjectPending))).scalar_one()


async def test_a_put_is_readable_until_it_is_uploaded():
    assert await _put(b"\x00frame") == "queued"
    [job] = await _claim()
    assert (job.org_id, job.call_ref, job.action, job.body) == (7, REF, "put", b"\x00frame")
    assert await _frame() == b"\x00frame"
    assert await _do(jobs.finish, job) is True
    assert await _frame() is None and await _count() == 0


async def test_a_claimed_job_is_not_taken_twice_before_its_lease_ends():
    await _put()
    assert len(await _claim()) == 1
    assert await _claim() == []
    await _make_due()
    assert [job.attempts for job in await _claim()] == [2]


async def test_the_longest_waiting_jobs_come_first():
    refs = [f"{n:032x}" for n in range(3)]
    for ref in refs:
        await _put(ref=ref)
    assert {job.call_ref for job in await _claim(limit=2)} == set(refs[:2])
    assert [job.call_ref for job in await _claim(limit=2)] == refs[2:]


async def test_a_worker_whose_lease_ended_cannot_finish_the_next_ones_job():
    await _put()
    [late] = await _claim()
    await _make_due()
    [current] = await _claim()
    assert await _do(jobs.finish, late) is False
    assert await _do(jobs.retry, late, due_at=utcnow_naive()) is False
    assert await _do(jobs.park, late, reason="conflict") is False
    assert await _do(jobs.finish, current) is True


async def test_a_delete_during_an_upload_drops_the_bytes_and_outlives_the_upload():
    await _put()
    [upload] = await _claim()
    await _delete()
    assert await _frame() is None
    assert await _do(jobs.finish, upload) is False
    [job] = await _claim()
    assert (job.action, job.body, job.called_at, job.attempts) == ("delete", None, None, 1)


async def test_a_delete_asked_again_during_a_delete_is_still_done():
    await _delete()
    [first] = await _claim()
    await _delete()
    assert await _do(jobs.finish, first) is False
    assert [job.action for job in await _claim()] == ["delete"]


async def test_a_late_worker_cannot_finish_a_job_queued_after_its_own_was_done():
    await _delete()
    [late] = await _claim()
    await _make_due()
    [current] = await _claim()
    await _do(jobs.finish, current)
    await _delete()
    [new] = await _claim()
    assert new.version == late.version
    assert await _do(jobs.finish, late) is False and await _count() == 1


async def test_a_put_never_replaces_a_delete():
    await _delete()
    assert await _put() == "deleting"
    assert await _frame() is None
    assert [job.action for job in await _claim()] == ["delete"]


async def test_the_same_put_twice_is_one_job_and_another_frame_is_refused():
    assert await _put(b"first") == "queued"
    assert await _put(b"first") == "queued"
    assert await _put(b"other") == "conflict"
    assert await _frame() == b"first" and await _count() == 1


async def test_a_delete_with_a_second_pass_runs_twice():
    await _delete(again_at=_in(15))
    await _delete_done()
    assert await _count() == 1 and await _claim() == []
    await _later(16)
    await _delete_done()
    assert await _count() == 0


async def test_a_delete_that_first_runs_after_the_second_pass_was_due_runs_once():
    await _delete(again_at=_in(15))
    await _later(16)
    await _delete_done()
    assert await _count() == 0


async def test_a_delete_that_began_before_the_second_pass_does_not_stand_in_for_it():
    await _delete(again_at=_in(2))
    [slow] = await _claim()
    await _do(_set_again_at, utcnow_naive())
    assert await _do(jobs.finish, slow) is True
    await _delete_done()
    assert await _count() == 0


async def _set_again_at(db, at):
    await db.execute(update(CallObjectPending).values(again_at=at))


@pytest.mark.parametrize("first_pass_done", [False, True])
@pytest.mark.parametrize("asked", [None, -5, 5], ids=["at-once", "older-request", "nearer"])
async def test_no_other_request_cancels_or_shortens_a_promised_pass(first_pass_done, asked):
    await _delete(again_at=_in(15))
    if first_pass_done:
        await _delete_done()
    await _delete(again_at=None if asked is None else _in(asked))
    await _delete_done()
    await _later(14)
    assert await _claim() == [] and await _count() == 1
    await _later(2)
    await _delete_done()
    assert await _count() == 0


async def test_a_later_promise_replaces_an_earlier_one():
    await _delete(again_at=_in(15))
    await _delete_done()
    await _delete(again_at=_in(30))
    await _delete_done()
    await _later(16)
    assert await _claim() == []
    await _later(15)
    await _delete_done()
    assert await _count() == 0


async def test_a_claim_that_rolls_back_leaves_the_job_to_the_next_worker():
    await _put()
    async with session_maker() as db:
        assert len(await jobs.claim(db, limit=10, lease=LEASE)) == 1
        await db.rollback()
    assert [job.attempts for job in await _claim()] == [1]


async def test_a_refused_put_does_not_quote_the_frame():
    marker = b"asked-by-a-customer"
    with pytest.raises(jobs.NotQueued) as refused:
        await _put(marker, ref=None)
    shown = "".join(traceback.format_exception(refused.value))
    assert "NotQueued" in shown and marker.decode() not in shown and marker.hex() not in shown


async def test_a_failed_job_waits_until_its_time():
    await _put()
    [job] = await _claim()
    assert await _do(jobs.retry, job, due_at=utcnow_naive() + timedelta(hours=1)) is True
    await _do(jobs.finish, job)
    assert await _claim() == [] and await _frame() == b"frame"


async def test_a_parked_upload_stays_readable_and_can_still_be_deleted():
    await _put()
    [job] = await _claim()
    assert await _do(jobs.park, job, reason="conflict") is True
    await _make_due()
    assert await _claim() == [] and await _frame() == b"frame"
    await _delete()
    assert await _frame() is None
    assert [job.action for job in await _claim()] == ["delete"]


async def test_a_delete_reaches_only_the_named_calls_of_its_team():
    await _put(org_id=7)
    await _put(ref=REF + ":r1", org_id=7)
    await _put(org_id=70)
    await _delete(REF, org_id=7)
    assert await _frame(org_id=7) is None
    assert await _frame(REF + ":r1", org_id=7) == await _frame(org_id=70) == b"frame"


async def test_many_calls_are_deleted_in_one_request():
    refs = [f"{n:032x}" for n in range(2_500)]
    await _put(ref=refs[1_700])
    await _delete(*refs, refs[0])
    assert await _count() == 2_500 and await _frame(refs[1_700]) is None


async def test_a_delete_that_rolls_back_leaves_the_put():
    await _put()
    async with session_maker() as db:
        await jobs.queue_deletes(db, org_id=7, call_refs=[REF])
        await db.rollback()
    assert await _frame() == b"frame"


async def test_two_workers_at_once_never_share_a_job():
    for n in range(20):
        await _put(ref=f"{n:032x}")
    taken = [job.call_ref for batch in await asyncio.gather(*(_claim(limit=10) for _ in range(4))) for job in batch]
    assert len(taken) == len(set(taken))
    taken += [job.call_ref for job in await _claim(limit=20)]
    assert sorted(taken) == [f"{n:032x}" for n in range(20)]


async def test_a_put_that_waits_for_a_delete_sees_it():
    async with session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("SQLite has one writer")
        await jobs.queue_deletes(db, org_id=7, call_refs=[REF])
        put = asyncio.create_task(_put())
        done, _ = await asyncio.wait([put], timeout=0.3)
        assert not done
        await db.commit()
    assert await put == "deleting"
