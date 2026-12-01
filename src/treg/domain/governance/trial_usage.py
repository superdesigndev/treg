"""Places taken from a provider's trial pool, per team and UTC day (`TrialUsage`).

The only writer of `trialusage`. Nothing here commits; the caller's transaction owns it.
"""

from datetime import datetime

from sqlalchemy import exists, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...infra import team_guard
from ...models import Org, TrialUsage


def _postgres(db: AsyncSession) -> bool:
    return db.get_bind().dialect.name == "postgresql"


async def _bound_lock_wait(db: AsyncSession, lock_timeout_ms: int | None) -> None:
    if lock_timeout_ms is not None and _postgres(db):
        # At least 1 ms: PostgreSQL reads 0 as no timeout at all.
        await db.execute(text(f"SET LOCAL lock_timeout = '{max(1, int(lock_timeout_ms))}ms'"))


def _insert(db: AsyncSession):
    if _postgres(db):
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


async def take(db: AsyncSession, org_id: int, provider: str, day: str, allowance: int, *,
               lock_timeout_ms: int | None = None) -> bool:
    """Take one place from the team's trial of `provider` on `day`, or say no. ONE upsert.

    The conflict clause's WHERE is the check and its SET is the count, so N concurrent calls
    cannot each read a figure under the allowance and together exceed it: the row lock orders
    them, and each re-reads `used` after the one before it committed. PostgreSQL locks the
    conflicting row even when that WHERE refuses, so a team already at its allowance is refused
    by a plain read first and takes no lock. `lock_timeout_ms` bounds the wait for the row on
    PostgreSQL; past it the statement fails.

    The team's guard is held shared to the end of the transaction, so a deletion of the team
    either waits for this place to commit and sweeps it, or has already removed the team, and
    then nothing is taken."""
    if allowance <= 0:
        return False
    await _bound_lock_wait(db, lock_timeout_ms)
    if not await team_guard.share_if_there(db, org_id):
        return False
    if await used(db, org_id, provider, day) >= allowance:
        return False
    stmt = _insert(db)(TrialUsage).values(org_id=org_id, provider=provider, day=day, used=1)
    table = TrialUsage.__table__
    stmt = stmt.on_conflict_do_update(
        index_elements=["org_id", "provider", "day"],
        set_={"used": table.c.used + 1},
        where=table.c.used < allowance,
    ).returning(table.c.used)
    return (await db.execute(stmt)).first() is not None


async def give_back(db: AsyncSession, org_id: int, provider: str, day: str, *,
                    taken_at: datetime, lock_timeout_ms: int | None = None) -> None:
    """Return one place `take` admitted on `day`, at `taken_at`. Never below 0; a place taken
    before midnight goes back to its own day, never to the new one. Under the team's guard, like
    `take`: a return that comes after its team's deletion changes nothing, even where a later team
    was given the same id (SQLite reuses the highest one), since that team was created after the
    place was taken."""
    await _bound_lock_wait(db, lock_timeout_ms)
    await team_guard.share(db, org_id)
    await db.execute(
        update(TrialUsage)
        .where(TrialUsage.org_id == org_id, TrialUsage.provider == provider,
               TrialUsage.day == day, TrialUsage.used > 0,
               exists().where(Org.id == org_id, Org.created_at <= taken_at))
        .values(used=TrialUsage.used - 1)
    )


async def used(db: AsyncSession, org_id: int, provider: str, day: str) -> int:
    """The places the team holds on `day`: calls answered 2xx plus calls still in flight."""
    return (await db.execute(select(TrialUsage.used).where(
        TrialUsage.org_id == org_id, TrialUsage.provider == provider,
        TrialUsage.day == day))).scalar() or 0
