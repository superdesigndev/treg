"""Stored archive bodies waiting to be deleted from object storage: every write to
`archiveobjectpending`, in the caller's session (no commit).

Whoever deletes archive rows records the objects that may have lost their last snapshot;
`application.archive_retention` deletes them after a grace period, if nothing references them. The
recorder reads the table `FOR SHARE` (`archive._object_may_be_gone`), and records a body again when
it uploaded one whose delete had started."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import delete, update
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
        statement = insert(ArchiveObjectPending).values(
            [{"content_hash": h, "recorded_at": now} for h in ordered[start:start + _HASH_CHUNK]])
        # Recorded again: a new grace period. `deleting` stays as it was: once a delete was
        # attempted the object may be gone, and a recorder that sees the mark keeps its own copy.
        await db.execute(statement.on_conflict_do_update(
            index_elements=[ArchiveObjectPending.content_hash],
            set_={"recorded_at": statement.excluded.recorded_at, "deleted_at": None, "attempts": 0}))


async def mark_deleting(db: AsyncSession, content_hash: str, *, due_before: datetime) -> datetime | None:
    """Mark one due body -> when it was recorded, or None if it is no longer due."""
    return (await db.execute(
        update(ArchiveObjectPending)
        .where(ArchiveObjectPending.content_hash == content_hash,
               ArchiveObjectPending.deleted_at.is_(None),
               ArchiveObjectPending.recorded_at <= due_before)
        .values(deleting=True)
        .returning(ArchiveObjectPending.recorded_at))).scalar()


async def drop(db: AsyncSession, content_hash: str, *, recorded_at: datetime) -> bool:
    """Forget a body that is still referenced -> whether it was. One recorded again since
    `recorded_at` stays: whoever recorded it was deleting the reference just seen."""
    return bool((await db.execute(delete(ArchiveObjectPending).where(
        ArchiveObjectPending.content_hash == content_hash,
        ArchiveObjectPending.recorded_at == recorded_at))).rowcount)


async def reopen_if_deleting(db: AsyncSession, content_hash: str) -> bool:
    """For a recorder that uploaded this body -> whether a delete had started, so the recorder must
    keep its own copy. Its upload may have come after that delete and no snapshot will name it, so
    the body is recorded again, to be deleted once more."""
    return bool((await db.execute(
        update(ArchiveObjectPending)
        .where(ArchiveObjectPending.content_hash == content_hash, ArchiveObjectPending.deleting.is_(True))
        .values(recorded_at=utcnow_naive(), deleted_at=None, attempts=0))).rowcount)


async def mark_deleted(db: AsyncSession, content_hash: str, *, recorded_at: datetime) -> None:
    """The object is gone; the row stays as a tombstone until `forget_deleted`. One recorded again
    since `recorded_at` stays pending: the body may have been uploaded after the delete."""
    await db.execute(update(ArchiveObjectPending)
                     .where(ArchiveObjectPending.content_hash == content_hash,
                            ArchiveObjectPending.recorded_at == recorded_at)
                     .values(deleted_at=utcnow_naive()))


async def move_back(db: AsyncSession, content_hash: str) -> None:
    """A delete failed: to the back of the queue."""
    await db.execute(update(ArchiveObjectPending)
                     .where(ArchiveObjectPending.content_hash == content_hash,
                            ArchiveObjectPending.deleted_at.is_(None))
                     .values(recorded_at=utcnow_naive(), attempts=ArchiveObjectPending.attempts + 1))


async def forget_deleted(db: AsyncSession, *, before: datetime) -> None:
    await db.execute(delete(ArchiveObjectPending).where(ArchiveObjectPending.deleted_at < before))
