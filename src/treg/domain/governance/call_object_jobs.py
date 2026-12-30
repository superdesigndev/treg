"""Call objects that must still be uploaded or deleted: every write to `callobjectpending`, in the
caller's session (no commit). The rules are in docs/context/architecture/archive.md, "Call objects".
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallObjectPending
from ...timeutil import utcnow_naive

_REFS_PER_STATEMENT = 1_000
# An upload that timed out can still be stored for a while: a delete is done once one began after this.
DELETE_AGAIN_AFTER = timedelta(minutes=15)


@dataclass(frozen=True)
class Job:
    """A claimed row. It stays this worker's until the lease ends or the row's version moves."""

    id: int
    version: int
    org_id: int
    call_ref: str
    action: Literal["put", "delete"]
    body: bytes | None
    called_at: datetime | None
    attempts: int
    claimed_at: datetime


class NotQueued(RuntimeError):
    """The database refused a put. Names the kind of error only: the database's own message can quote
    the frame."""


def _insert(db: AsyncSession):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(CallObjectPending)


@dataclass(frozen=True)
class Queued:
    action: Literal["put", "delete"]
    body: bytes | None


async def queued(db: AsyncSession, org_id: int, call_ref: str) -> Queued | None:
    """What is still to be done for this call, parked work included: a parked put is readable."""
    row = (await db.execute(select(CallObjectPending.action, CallObjectPending.body).where(
        CallObjectPending.org_id == org_id, CallObjectPending.call_ref == call_ref))).first()
    return None if row is None else Queued(*row)


async def queue_put(db: AsyncSession, *, org_id: int, call_ref: str, body: bytes,
                    called_at: datetime) -> Literal["queued", "deleting", "conflict"]:
    """Keep a frame until a worker has uploaded it. `deleting`: a delete of this call is queued and
    stays. `conflict`: another frame of this call is queued and stays."""
    now = utcnow_naive()
    try:
        added = (await db.execute(_insert(db).values(
            org_id=org_id, call_ref=call_ref, action="put", body=body, called_at=called_at,
            due_at=now, created_at=now)
            .on_conflict_do_nothing(index_elements=["org_id", "call_ref"])
            .returning(CallObjectPending.id))).scalar_one_or_none()
    except StatementError as exc:
        raise NotQueued(type(exc.orig or exc).__name__) from None
    if added is not None:
        return "queued"
    # Locked, so the answer still holds when the caller commits.
    there = (await db.execute(
        select(CallObjectPending.action, CallObjectPending.body)
        .where(CallObjectPending.org_id == org_id, CallObjectPending.call_ref == call_ref)
        .with_for_update())).first()
    if there is None:       # a worker finished it in between: the object is stored, or was deleted
        return await queue_put(db, org_id=org_id, call_ref=call_ref, body=body, called_at=called_at)
    if there.action == "delete":
        return "deleting"
    return "queued" if there.body == body else "conflict"


async def queue_deletes(db: AsyncSession, *, org_id: int, call_refs: Collection[str],
                        again_at: datetime | None = None) -> None:
    """Delete these calls' objects now and, with `again_at`, once more from then: an upload that
    timed out can still be stored after the first delete. The latest `again_at` asked for holds,
    whatever is asked or done before it. A queued put becomes the delete and loses
    its bytes, and a worker that holds the row can no longer finish it."""
    now, ordered = utcnow_naive(), sorted(set(call_refs))   # one order, so two callers cannot deadlock
    for start in range(0, len(ordered), _REFS_PER_STATEMENT):
        statement = _insert(db).values([
            {"org_id": org_id, "call_ref": ref, "action": "delete", "due_at": now, "again_at": again_at,
             "created_at": now} for ref in ordered[start:start + _REFS_PER_STATEMENT]])
        asked, promised = statement.excluded.again_at, CallObjectPending.again_at
        await db.execute(statement.on_conflict_do_update(
            index_elements=["org_id", "call_ref"],
            set_={"action": "delete", "body": None, "called_at": None, "due_at": now,
                  "again_at": case((promised.is_(None), asked), (asked > promised, asked), else_=promised),
                  "version": CallObjectPending.version + 1, "attempts": 0, "failed": None}))


async def any_upload_of_team(db: AsyncSession, org_id: int) -> bool:
    """Whether a call of the team waits to be uploaded. A queued delete is no such sign: it is also
    asked for where nobody can tell how a call was kept."""
    return (await db.execute(select(CallObjectPending.id).where(
        CallObjectPending.org_id == org_id, CallObjectPending.action == "put").limit(1))).first() is not None


async def with_work(db: AsyncSession, org_id: int, call_refs: Collection[str]) -> set[str]:
    """Which of these calls have an upload or a delete still to do, parked work included."""
    ordered, found = sorted(set(call_refs)), set()
    for start in range(0, len(ordered), _REFS_PER_STATEMENT):
        found |= set((await db.execute(select(CallObjectPending.call_ref).where(
            CallObjectPending.org_id == org_id,
            CallObjectPending.call_ref.in_(ordered[start:start + _REFS_PER_STATEMENT])))).scalars())
    return found


async def waits(db: AsyncSession, org_id: int, call_ref: str) -> Literal["queued", "parked"] | None:
    """Whether a worker has still something to do for this call, or no worker ever will."""
    parked = (await db.execute(select(CallObjectPending.due_at.is_(None)).where(
        CallObjectPending.org_id == org_id, CallObjectPending.call_ref == call_ref))).scalar_one_or_none()
    return None if parked is None else "parked" if parked else "queued"


async def drop_team(db: AsyncSession, org_id: int) -> None:
    """All of the team's calls so far are erased, by a cutoff that has every object of them deleted. Locks
    the rows in the order of `queue_deletes`."""
    ref = CallObjectPending.call_ref
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(select(CallObjectPending.id).where(CallObjectPending.org_id == org_id)
                         .order_by(ref.collate("C")).with_for_update())
    await db.execute(delete(CallObjectPending).where(CallObjectPending.org_id == org_id))


async def claim(db: AsyncSession, *, limit: int, lease: timedelta) -> list[Job]:
    """Take the due rows that waited longest. Commit before the upload or delete; a worker that
    dies leaves its rows to the next claim after the lease."""
    now = utcnow_naive()
    due = (select(CallObjectPending.id).where(CallObjectPending.due_at <= now)
           .order_by(CallObjectPending.due_at, CallObjectPending.id).limit(limit))
    if db.get_bind().dialect.name == "postgresql":
        locked = due.with_for_update(skip_locked=True).cte("due")
        due = select(locked.c.id)
    # Else inline: Python's sqlite3 opens no transaction for a statement that begins with WITH.
    row = CallObjectPending
    taken = (await db.execute(
        update(row).where(row.id.in_(due))
        .values(version=row.version + 1, attempts=row.attempts + 1, due_at=now + lease)
        .returning(row.id, row.version, row.org_id, row.call_ref, row.action, row.body, row.called_at,
                   row.attempts)
        .execution_options(synchronize_session=False))).all()
    return [Job(*values, claimed_at=now) for values in taken]


async def finish(db: AsyncSession, job: Job) -> bool:
    """The upload or delete succeeded -> whether the row was still this worker's. False after an
    upload: the call may have been deleted meanwhile, even completely, so the caller must check."""
    if job.action == "delete":
        repeated = await db.execute(update(CallObjectPending)
                                    .where(*_held(job), CallObjectPending.again_at > job.claimed_at)
                                    .values(due_at=CallObjectPending.again_at, attempts=0,
                                            version=CallObjectPending.version + 1))
        if repeated.rowcount:
            return True
    return bool((await db.execute(delete(CallObjectPending).where(*_held(job)))).rowcount)


async def retry(db: AsyncSession, job: Job, *, due_at: datetime) -> bool:
    """The upload or delete failed and may succeed later -> whether the row was still this worker's."""
    return await _change(db, job, due_at=due_at)


async def park(db: AsyncSession, job: Job, *, reason: str) -> bool:
    """It can never succeed: no worker takes the row again, and a put keeps its bytes readable. Only
    a delete queued for the call moves it -> whether the row was still this worker's."""
    return await _change(db, job, due_at=None, failed=reason)


async def open_counts(db: AsyncSession) -> dict[str, int]:
    """The rows still to do, by kind: `put`, `delete` and, of either, `parked`; and the `bytes` of their frames."""
    row = CallObjectPending
    counts = dict.fromkeys(("put", "delete", "parked", "bytes"), 0)
    for action, parked, n, size in (await db.execute(select(
            row.action, row.due_at.is_(None), func.count(), func.coalesce(func.sum(func.length(row.body)), 0))
            .group_by(row.action, row.due_at.is_(None)))).all():
        counts["parked" if parked else action] += n
        counts["bytes"] += int(size)
    return counts


async def holds_more_than(db: AsyncSession, limit: int) -> bool:
    """Whether the frames that wait take more than `limit` bytes. PostgreSQL knows the table's size without
    reading it, but keeps that size when the frames are gone: a large table alone does not say that it is full."""
    if db.get_bind().dialect.name == "postgresql" and (await db.execute(
            text("SELECT pg_total_relation_size('callobjectpending')"))).scalar_one() <= limit:
        return False
    return ((await db.execute(select(func.sum(func.length(CallObjectPending.body))))).scalar_one() or 0) > limit


def _held(job: Job):
    return CallObjectPending.id == job.id, CallObjectPending.version == job.version


async def _change(db: AsyncSession, job: Job, **values) -> bool:
    return bool((await db.execute(update(CallObjectPending).where(*_held(job)).values(
        version=CallObjectPending.version + 1, **values))).rowcount)
