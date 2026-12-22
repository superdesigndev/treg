"""Removals of call records, for copies of `callrecord` kept outside this database: every write to
`callrecordremoval`, in the caller's session (no commit), so a removal that rolls back lists
nothing (docs/context/architecture/data-model.md, "Removals of call records")."""

from __future__ import annotations

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallRecordRemoval
from ...timeutil import utcnow_naive


async def record_team(db: AsyncSession, org_id: int) -> None:
    """The team is being deleted, with all its calls."""
    await db.execute(insert(CallRecordRemoval.__table__).values(
        created_at=utcnow_naive(), org_id=org_id, call_ref=None, trimmed=False))
