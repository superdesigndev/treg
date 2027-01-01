"""Do the uploads and deletes of call objects that are still to do (`treg-worker archive call-objects`;
docs/context/architecture/archive.md, "Call objects")."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from datetime import timedelta

from .. import call_frames
from ..call_frames import FrameError
from ..domain.governance import call_object_cutoffs, call_object_jobs, call_removals
from ..domain.governance.call_object_cutoffs import Cutoff
from ..domain.governance.call_object_jobs import Job
from ..infra import object_store
from ..infra.db import session_maker
from ..infra.object_store import CallObjectStore, ObjectStoreError
from ..timeutil import utcnow_naive
from . import call_object_erasure, call_objects, evidence_retention

log = logging.getLogger("treg.call_objects")

REQUEST_TIMEOUT_S = 60.0
_LEASE = timedelta(minutes=10)
_AT_ONCE = 8              # each job of a put holds its whole frame
_FIRST_WAIT, _LONGEST_WAIT = timedelta(seconds=30), timedelta(hours=1)
_TEAM_WAIT = timedelta(minutes=10)
_NEVER = {"conflict", "too_large", "invalid", "unreadable"}


async def run(*, max_seconds: float) -> dict:
    """Work until nothing is due or the time is over -> what was done, and what is still open."""
    deadline = time.monotonic() + max_seconds
    done: Counter[str] = Counter({"uploaded": 0, "deleted": 0, "failed": 0, "unreadable": 0})
    out: dict = {}
    bucket = call_objects.store(timeout_s=REQUEST_TIMEOUT_S)
    if bucket is not None:
        # Half the time at most, so that a queue that never empties cannot keep the teams from their turn.
        await _work_queue(bucket, done, until=deadline - max_seconds / 2)
        async with session_maker() as db:
            teams = await call_object_cutoffs.due(db)
        for team in teams:
            if time.monotonic() >= deadline:
                break
            try:
                await _erase_team(bucket, team, done, deadline)
            except Exception as exc:  # noqa: BLE001 - it stays due, and the other teams have their turn
                done["failed"] += 1
                log.error("call objects of a team not deleted: %s", type(exc).__name__)
        await _work_queue(bucket, done, until=deadline)
    async with session_maker() as db:
        out["open"] = {**await call_object_jobs.open_counts(db), "teams": await call_object_cutoffs.open_count(db)}
    if bucket is None and any(out["open"].values()):
        out["error"] = "no bucket is configured (archive_object_store_*), so nothing was done"
    return {**done, **out}


async def _work_queue(bucket: CallObjectStore, done: Counter[str], *, until: float) -> None:
    while time.monotonic() < until:
        async with session_maker() as db:
            claimed = await call_object_jobs.claim(db, limit=_AT_ONCE, lease=_LEASE)
            await db.commit()
        if not claimed:
            break
        async with asyncio.TaskGroup() as group:
            for job in claimed:
                group.create_task(_do(bucket, job, done))


async def _erase_team(bucket: CallObjectStore, team: Cutoff, done: Counter[str], deadline: float) -> None:
    now = utcnow_naive()
    began_at = team.pass_began_at or now
    result = await call_object_erasure.erase_team(bucket, team, deadline=deadline)
    done["deleted"] += result.deleted
    done["unreadable"] += result.unreadable
    if result.failed:
        done["failed"] += 1
        log.warning("call objects of a team not deleted: %s", result.failed)
    async with session_maker() as db:
        if result.whole:
            await call_object_cutoffs.finish(db, team, began_at=began_at)
        else:       # after the teams that are due already, which so get their turn
            await call_object_cutoffs.set_aside(db, team, position=result.position, began_at=began_at,
                                                due_at=now + _TEAM_WAIT if result.failed else utcnow_naive())
        await db.commit()


async def _do(bucket: CallObjectStore, job: Job, done: Counter[str]) -> None:
    try:
        await _one(bucket, job, done)
    except Exception as exc:  # noqa: BLE001 - its lease brings it back, and the other jobs go on
        done["failed"] += 1
        log.error("call object %s failed: %s", job.action, type(exc).__name__)


async def _one(bucket: CallObjectStore, job: Job, done: Counter[str]) -> None:
    try:
        await (_upload if job.action == "put" else _delete)(bucket, job, done)
    except ValueError as exc:       # an ObjectStoreError is one
        reason = exc.reason if isinstance(exc, ObjectStoreError) else "invalid"
        done["failed"] += 1
        log.warning("call object %s failed: %s", job.action, reason)
        async with session_maker() as db:
            if reason in _NEVER:
                await call_object_jobs.park(db, job, reason=reason)
            else:
                wait = min(_FIRST_WAIT * 2 ** min(job.attempts - 1, 10), _LONGEST_WAIT)
                await call_object_jobs.retry(db, job, due_at=utcnow_naive() + wait)
            await db.commit()


async def _upload(bucket: CallObjectStore, job: Job, done: Counter[str]) -> None:
    call = (job.org_id, job.call_ref, job.called_at)
    async with session_maker() as db:
        erased = await call_removals.erased(db, [call])
    if not erased:
        try:
            await asyncio.to_thread(call_frames.unpack, job.body, org_id=job.org_id, call_ref=job.call_ref)
        except FrameError:
            raise ObjectStoreError("unreadable") from None
        await _in_time(bucket.create_call(object_store.call_name(job.org_id, job.call_ref), job.body))
    async with session_maker() as db:
        # Whether or not the row was still this worker's: a delete can have come and gone meanwhile.
        await call_object_jobs.finish(db, job)
        if erased or await call_removals.erased(db, [call]):
            await call_object_jobs.queue_deletes(db, org_id=job.org_id, call_refs=[job.call_ref],
                                                 again_at=utcnow_naive() + call_object_jobs.DELETE_AGAIN_AFTER)
        else:
            done["uploaded"] += 1
        await db.commit()


async def _delete(bucket: CallObjectStore, job: Job, done: Counter[str]) -> None:
    await _in_time(bucket.delete_call(object_store.call_name(job.org_id, job.call_ref)))
    async with session_maker() as db:
        await evidence_retention.erase_late(db, job.org_id, job.call_ref)
        await call_object_jobs.finish(db, job)
        await db.commit()
    done["deleted"] += 1


async def _in_time(request) -> None:
    """Every failure of storage as an `ObjectStoreError`, within the lease."""
    try:
        async with asyncio.timeout(2 * REQUEST_TIMEOUT_S):
            await request
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - every storage failure is retried
        raise ObjectStoreError(object_store.failure_reason(exc)) from None
