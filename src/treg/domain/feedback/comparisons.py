"""Erasure of historical call comparison rows."""

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CallComparison


async def delete_for_org(db: AsyncSession, org_id: int) -> int:
    result = await db.execute(delete(CallComparison).where(CallComparison.org_id == org_id))
    return result.rowcount or 0
