"""Application use cases coordinating tag-dimension and tag-budget transactions."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.governance import budgets
from ..models import Org, TagBudget


async def apply_org_tag_settings(
    db: AsyncSession,
    org_id: int,
    *,
    budget_dims: list[str] | None,
    dims_sent: bool,
    primary_dim: str | None,
    primary_sent: bool,
) -> Org:
    """Lock the org row and apply tag-dimension updates inside the caller's settings transaction."""
    org = await budgets.lock_org(db, org_id)
    await budgets.apply_tag_settings(
        db, org, budget_dims=budget_dims, dims_sent=dims_sent,
        primary_dim=primary_dim, primary_sent=primary_sent,
    )
    return org


async def set_tag_budget(
    db: AsyncSession, org_id: int, dim: str, val: str, fields: dict,
) -> TagBudget:
    """Lock the org row, upsert a tag budget (declaring the dimension if needed), and commit once."""
    org = await budgets.lock_org(db, org_id)
    row = await budgets.upsert_tag_budget(db, org, dim, val, fields=fields)
    await db.commit()
    return row


async def delete_tag_budget(db: AsyncSession, org_id: int, dim: str, val: str) -> bool:
    """Delete one tag budget if it exists and commit."""
    result = await budgets.tag_budget(db, org_id, dim, val)
    if result.row is None:
        return False
    await db.delete(result.row)
    await db.commit()
    return True
