"""Promo campaign links (`/?promo=<code>`): what the landing page offers, and the staff use cases that
create, change and list campaigns (docs/context/architecture/money.md "Promo campaigns"). The spot
itself is taken at team creation, in `signup._grant_signup_promo`."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..domain.identity import promotions
from ..infra.db import admin_session_maker
from ..models import CreditBlock, PromoCampaign


async def landing_offer(db: AsyncSession, code: str) -> int | None:
    """The amount, in micro-USD, a new account made through `code` would get right now, or None."""
    campaign = await promotions.open_campaign(db, code)
    return promotions.next_amount(campaign) if campaign is not None else None


def _row(campaign: PromoCampaign, teams: int = 0, remaining_micro: int = 0) -> dict:
    return {
        "code": campaign.code,
        "amount_micro": campaign.amount_micro,
        "tiers": campaign.tiers,
        "next_amount_micro": promotions.next_amount(campaign),
        "cap": campaign.cap,
        "claimed": campaign.claimed,
        "spots_left": max(0, campaign.cap - campaign.claimed),
        "ends_at": campaign.ends_at.isoformat() if campaign.ends_at else None,
        "video_allowed": campaign.video_allowed,
        "active": campaign.active,
        "note": campaign.note,
        "teams": teams,
        "unspent_micro": remaining_micro,
        "created_at": campaign.created_at.isoformat(),
        "updated_at": campaign.updated_at.isoformat(),
    }


async def create(*, code: str, amount_micro: int, cap: int, ends_at: datetime | None,
                 video_allowed: bool, note: str, tiers: list | None = None) -> dict:
    async with admin_session_maker() as db:
        campaign = await promotions.create_campaign(
            db, code=code, amount_micro=amount_micro, tiers=tiers, cap=cap, ends_at=ends_at,
            video_allowed=video_allowed, note=note)
        try:
            await db.commit()
        except IntegrityError as exc:
            raise promotions.CampaignError(f"campaign {campaign.code!r} already exists") from exc
        await db.refresh(campaign)
        return _row(campaign)


async def change(code: str, changes: dict) -> dict:
    async with admin_session_maker() as db:
        campaign = await promotions.change_campaign(db, code, changes)
        await db.commit()
        await db.refresh(campaign)
        return _row(campaign)


async def listing() -> list[dict]:
    async with admin_session_maker() as db:
        campaigns = (await db.execute(select(PromoCampaign).order_by(PromoCampaign.id))).scalars().all()
        usage = dict(((cid, (int(teams), int(left))) for cid, teams, left in (await db.execute(
            select(CreditBlock.campaign_id, func.count(func.distinct(CreditBlock.org_id)),
                   func.coalesce(func.sum(CreditBlock.remaining_micro), 0))
            .where(CreditBlock.kind == "campaign", CreditBlock.campaign_id.is_not(None))
            .group_by(CreditBlock.campaign_id))).all()))
    return [_row(c, *usage.get(c.id, (0, 0))) for c in campaigns]
