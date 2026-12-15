"""Erasure of historical call comparison rows."""

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallComparison


async def delete_for_org(db: AsyncSession, org_id: int) -> int:
    result = await db.execute(delete(CallComparison).where(CallComparison.org_id == org_id))
    return result.rowcount or 0


def _of_calls(org_id: int, call_refs: list[str]):
    return (CallComparison.org_id == org_id,
            or_(CallComparison.call_ref.in_(call_refs), CallComparison.b_call_ref.in_(call_refs)))


async def count_for_calls(db: AsyncSession, org_id: int, call_refs: list[str]) -> int:
    if not call_refs:
        return 0
    return int((await db.execute(
        select(func.count()).select_from(CallComparison).where(*_of_calls(org_id, call_refs))
    )).scalar_one())


async def delete_for_calls(db: AsyncSession, org_id: int, call_refs: list[str]) -> int:
    """The team's comparisons where either side is one of `call_refs`: they hold the call's
    input and both answers."""
    if not call_refs:
        return 0
    result = await db.execute(delete(CallComparison).where(*_of_calls(org_id, call_refs)))
    return result.rowcount or 0
