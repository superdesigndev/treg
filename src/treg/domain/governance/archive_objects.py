"""Stored archive bodies waiting to be deleted from object storage: every write to
`archiveobjectpending`, in the caller's session (no commit).

Whoever deletes archive rows records the objects that may have lost their last snapshot;
`application.archive_retention` deletes them after a grace period, if nothing references them. The
recorder reads a body's row before it names the object (`reopen_if_deleting`)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import ArchiveObjectPending
from ...timeutil import utcnow_naive

# Hashes per statement when recording.
_HASH_CHUNK = 5_000


async def record(db: AsyncSession, hashes: Collection[str]) -> None:
    """Record bodies for a later delete. Call it once per transaction, after its last archive row
    is deleted: a recorder locks its key and then reads these rows, so a transaction that still
    needs a key while it holds one of them can deadlock with it."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    now, ordered = utcnow_naive(), sorted(hashes)       # one order, so two writers cannot deadlock
    for start in range(0, len(ordered), _HASH_CHUNK):
        # `deleting` is spelled out: SQLite reads the column's server default back as true.
        statement = insert(ArchiveObjectPending).values(
            [{"content_hash": h, "recorded_at": now, "deleting": False} for h in ordered[start:start + _HASH_CHUNK]])
        # Recorded again: a new grace period. `deleting` stays as it was: once a delete was
        # attempted the object may be gone, and a recorder that sees the mark keeps its own copy.
        await db.execute(statement.on_conflict_do_update(
            index_elements=[ArchiveObjectPending.content_hash],
            set_={"recorded_at": statement.excluded.recorded_at, "deleted_at": None, "attempts": 0}))


async def mark_deleting(db: AsyncSession, content_hash: str, *, due_before: datetime):
    """Mark one due body -> its `recorded_at` and `attempts`, or None if it is no longer due."""
    return (await db.execute(
        update(ArchiveObjectPending)
        .where(ArchiveObjectPending.content_hash == content_hash,
               ArchiveObjectPending.deleted_at.is_(None),
               ArchiveObjectPending.recorded_at <= due_before)
        .values(deleting=True)
        .returning(ArchiveObjectPending.recorded_at, ArchiveObjectPending.attempts))).first()


async def drop(db: AsyncSession, content_hash: str, *, recorded_at: datetime) -> bool:
    """Forget a body that is still referenced -> whether it was. One recorded again since
    `recorded_at` stays: whoever recorded it was deleting the reference just seen."""
    return bool((await db.execute(delete(ArchiveObjectPending).where(
        ArchiveObjectPending.content_hash == content_hash,
        ArchiveObjectPending.recorded_at == recorded_at))).rowcount)


async def is_deleting(db: AsyncSession, content_hash: str) -> bool:
    """Whether a delete of this body's object has started, read without a lock: for a recorder
    about to upload it. `reopen_if_deleting` decides."""
    return bool((await db.execute(select(ArchiveObjectPending.deleting).where(
        ArchiveObjectPending.content_hash == content_hash))).scalar())


async def reopen_if_deleting(db: AsyncSession, content_hash: str) -> bool:
    """For a recorder about to name this body's object -> whether a delete had started, so the
    recorder must keep its own copy. Its upload may have come after that delete and no snapshot
    will name it, so the body is deleted once more: a tombstone becomes pending again, and a delete
    still running finds `attempts` moved. A pending row keeps its `recorded_at`, or a body recorded
    often would never be due.

    Locked `FOR UPDATE` from the start: two recorders that shared the lock could not both write."""
    row = (await db.execute(
        select(ArchiveObjectPending.deleting, ArchiveObjectPending.deleted_at)
        .where(ArchiveObjectPending.content_hash == content_hash)
        .with_for_update())).first()
    if row is None or not row.deleting:
        return False
    changed = ({"attempts": ArchiveObjectPending.attempts + 1} if row.deleted_at is None else
               {"attempts": 0, "deleted_at": None, "recorded_at": utcnow_naive()})
    await db.execute(update(ArchiveObjectPending)
                     .where(ArchiveObjectPending.content_hash == content_hash).values(**changed))
    return True


async def mark_deleted(db: AsyncSession, content_hash: str, *, recorded_at: datetime, attempts: int) -> None:
    """The object is gone; the row stays as a tombstone until `forget_deleted`. One that changed
    since `mark_deleting` stays pending: the body may have been uploaded after the delete."""
    await db.execute(update(ArchiveObjectPending)
                     .where(ArchiveObjectPending.content_hash == content_hash,
                            ArchiveObjectPending.recorded_at == recorded_at,
                            ArchiveObjectPending.attempts == attempts)
                     .values(deleted_at=utcnow_naive()))


async def move_back(db: AsyncSession, content_hash: str) -> None:
    """A delete failed: to the back of the queue."""
    await db.execute(update(ArchiveObjectPending)
                     .where(ArchiveObjectPending.content_hash == content_hash,
                            ArchiveObjectPending.deleted_at.is_(None))
                     .values(recorded_at=utcnow_naive(), attempts=ArchiveObjectPending.attempts + 1))


async def forget_deleted(db: AsyncSession, *, before: datetime) -> None:
    await db.execute(delete(ArchiveObjectPending).where(ArchiveObjectPending.deleted_at < before))
