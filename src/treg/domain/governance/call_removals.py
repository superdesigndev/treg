"""Removals of call records, for copies of `callrecord` kept outside this database: every write to
`callrecordremoval`, in the caller's session (no commit), so a removal that rolls back lists
nothing (docs/context/architecture/data-model.md, "Removals of call records")."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallRecordRemoval
from ...timeutil import utcnow_naive


async def record_team(db: AsyncSession, org_id: int) -> None:
    """The team is being deleted, with all its calls."""
    await db.execute(insert(CallRecordRemoval.__table__).values(
        created_at=utcnow_naive(), org_id=org_id, call_ref=None, trimmed=False))


async def record_calls(db: AsyncSession, org_id: int, *, unlinked: Collection[str],
                       trimmed: Collection[str]) -> None:
    """An erasure cleared the archive pointers of the `unlinked` calls and the stored request of
    the `trimmed` ones: one row per call ref, whether or not a call record held anything to clear,
    since a copy may still hold it."""
    now, cut = utcnow_naive(), set(trimmed)
    rows = [{"created_at": now, "org_id": org_id, "call_ref": ref, "trimmed": ref in cut}
            for ref in sorted(cut | set(unlinked))]
    if rows:
        await db.execute(insert(CallRecordRemoval.__table__), rows)   # one executemany
