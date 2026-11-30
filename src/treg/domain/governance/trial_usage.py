"""Places taken from a provider's trial pool, per team and UTC day (`TrialUsage`).

The only writer of `trialusage`. Nothing here commits; the caller's transaction owns it.
"""

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import TrialUsage


def _insert(db: AsyncSession):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


async def take(db: AsyncSession, org_id: int, provider: str, day: str, allowance: int) -> bool:
    """Take one place from the team's trial of `provider` on `day`, or say no. ONE upsert.

    The conflict clause's WHERE is the check and its SET is the count, so N concurrent calls
    cannot each read a figure under the allowance and together exceed it: the row lock orders
    them, and each re-reads `used` after the one before it committed. A refused call writes
    nothing and locks nothing, so a team at its allowance hammering the gate reads exactly
    `allowance`."""
    if allowance <= 0:
        return False
    stmt = _insert(db)(TrialUsage).values(org_id=org_id, provider=provider, day=day, used=1)
    table = TrialUsage.__table__
    stmt = stmt.on_conflict_do_update(
        index_elements=["org_id", "provider", "day"],
        set_={"used": table.c.used + 1},
        where=table.c.used < allowance,
    ).returning(table.c.used)
    return (await db.execute(stmt)).first() is not None


async def give_back(db: AsyncSession, org_id: int, provider: str, day: str) -> None:
    """Return one place `take` admitted on `day`. Never below 0; a place taken before midnight
    goes back to its own day, never to the new one."""
    await db.execute(
        update(TrialUsage)
        .where(TrialUsage.org_id == org_id, TrialUsage.provider == provider,
               TrialUsage.day == day, TrialUsage.used > 0)
        .values(used=TrialUsage.used - 1)
    )


async def used(db: AsyncSession, org_id: int, provider: str, day: str) -> int:
    """The places the team holds on `day`: calls answered 2xx plus calls still in flight."""
    return (await db.execute(select(TrialUsage.used).where(
        TrialUsage.org_id == org_id, TrialUsage.provider == provider,
        TrialUsage.day == day))).scalar() or 0
