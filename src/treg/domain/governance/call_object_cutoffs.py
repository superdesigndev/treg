"""The moment up to which a team's call objects are erased: every write to `callobjectcutoff`, in the
caller's session (no commit). The rules are in docs/context/architecture/archive.md, "Call objects"."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallObjectCutoff
from ...timeutil import utcnow_naive


@dataclass(frozen=True)
class Cutoff:
    org_id: int
    before: datetime
    again_at: datetime
    position: str | None = None       # the last object that an unfinished pass was done with
    pass_began_at: datetime | None = None


async def erase_before(db: AsyncSession, org_id: int, before: datetime, *, again_at: datetime) -> None:
    """The team's calls that began before `before` are erased from now on. What is stored of them is
    due now, from the first object, and once more from `again_at`. Neither moment ever moves back."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
        later = func.greatest
    else:
        from sqlalchemy.dialects.sqlite import insert
        later = func.max
    row = CallObjectCutoff
    statement = insert(row).values(org_id=org_id, before=before, due_at=utcnow_naive(), again_at=again_at)
    await db.execute(statement.on_conflict_do_update(index_elements=["org_id"], set_={
        "before": later(row.before, statement.excluded.before), "due_at": statement.excluded.due_at,
        "again_at": later(row.again_at, statement.excluded.again_at), "position": None, "pass_began_at": None}))


async def before(db: AsyncSession, org_id: int) -> datetime | None:
    """The team's calls that began before this are erased."""
    return (await db.execute(select(CallObjectCutoff.before).where(CallObjectCutoff.org_id == org_id))).scalar_one_or_none()


async def due(db: AsyncSession) -> list[Cutoff]:
    """The teams with something still to delete, the longest waiting first."""
    row = CallObjectCutoff
    return [Cutoff(*values) for values in (await db.execute(
        select(row.org_id, row.before, row.again_at, row.position, row.pass_began_at).where(row.due_at <= utcnow_naive())
        .order_by(row.due_at, row.org_id))).all()]


async def finish(db: AsyncSession, done: Cutoff, *, began_at: datetime) -> None:
    """Everything stored up to this cutoff was deleted, by a pass that began at `began_at`: the last
    pass if that was after `again_at`. A cutoff that moved meanwhile stays due."""
    await db.execute(update(CallObjectCutoff)
                     .where(*_unmoved(done))
                     .values(due_at=None if began_at > done.again_at else done.again_at,
                             position=None, pass_began_at=None))


async def set_aside(db: AsyncSession, team: Cutoff, *, position: str | None, began_at: datetime,
                    due_at: datetime) -> None:
    """The pass that began at `began_at` failed or ran out of time after `position`, and goes on there
    from `due_at`, behind the teams that are due before. Not where the cutoff moved meanwhile."""
    await db.execute(update(CallObjectCutoff).where(*_unmoved(team), CallObjectCutoff.due_at.is_not(None))
                     .values(due_at=due_at, position=position, pass_began_at=began_at))


def _unmoved(team: Cutoff):
    return (CallObjectCutoff.org_id == team.org_id, CallObjectCutoff.before == team.before,
            CallObjectCutoff.again_at == team.again_at)


async def open_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(CallObjectCutoff)
                             .where(CallObjectCutoff.due_at.is_not(None)))).scalar_one()
