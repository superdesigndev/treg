"""Rules for durable resources created through a shared provider account."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..models import ProviderResource
from ..timeutil import utcnow_naive


ACTIVE = "active"
DELETED = "deleted"


class ResourceCollision(Exception):
    """An upstream id is already assigned to a different organization."""


async def list_for_org(
    db: AsyncSession, org_id: int, *, provider: str = "", resource_kind: str = "",
    include_deleted: bool = False,
) -> list[ProviderResource]:
    query = select(ProviderResource).where(ProviderResource.org_id == org_id)
    if provider:
        query = query.where(ProviderResource.provider == provider)
    if resource_kind:
        query = query.where(ProviderResource.resource_kind == resource_kind)
    if not include_deleted:
        query = query.where(ProviderResource.status == ACTIVE)
    return list((await db.execute(
        query.order_by(ProviderResource.created_at.desc(), ProviderResource.id.desc())
    )).scalars().all())


async def owned(
    db: AsyncSession, org_id: int, provider: str, resource_kind: str, upstream_id: str,
    *, include_deleted: bool = False,
) -> ProviderResource | None:
    query = select(ProviderResource).where(
        ProviderResource.org_id == org_id,
        ProviderResource.provider == provider,
        ProviderResource.resource_kind == resource_kind,
        ProviderResource.upstream_id == upstream_id,
    )
    if not include_deleted:
        query = query.where(ProviderResource.status == ACTIVE)
    return (await db.execute(query)).scalars().one_or_none()


async def owns_any(
    db: AsyncSession, org_id: int, provider: str, resource_kind: str, upstream_ids: Sequence[str],
    *, include_deleted: bool = False,
) -> bool:
    """Whether the team made any of these on treg's account."""
    query = select(ProviderResource.id).where(
        ProviderResource.org_id == org_id,
        ProviderResource.provider == provider,
        ProviderResource.resource_kind == resource_kind,
        ProviderResource.upstream_id.in_(upstream_ids),
    )
    if not include_deleted:
        query = query.where(ProviderResource.status == ACTIVE)
    return (await db.execute(query.limit(1))).first() is not None


async def assigned(
    db: AsyncSession, provider: str, resource_kind: str, upstream_id: str,
) -> ProviderResource | None:
    """Return any durable assignment for an upstream id, including deleted resources."""
    return (await db.execute(select(ProviderResource).where(
        ProviderResource.provider == provider,
        ProviderResource.resource_kind == resource_kind,
        ProviderResource.upstream_id == upstream_id,
    ))).scalars().one_or_none()


async def register(
    db: AsyncSession, *, org_id: int, provider: str, resource_kind: str,
    upstream_id: str, display_name: str, created_by: str, source_call_id: str,
    key_slot: str | None = None,
) -> ProviderResource:
    existing = (await db.execute(select(ProviderResource).where(
        ProviderResource.provider == provider,
        ProviderResource.resource_kind == resource_kind,
        ProviderResource.upstream_id == upstream_id,
    ))).scalars().one_or_none()
    if existing is not None:
        if existing.org_id != org_id:
            raise ResourceCollision(upstream_id)
        existing.status = ACTIVE
        existing.deleted_at = None
        existing.updated_at = utcnow_naive()
        if display_name.strip():
            existing.display_name = display_name.strip()[:200]
        return existing
    row = ProviderResource(
        org_id=org_id,
        provider=provider,
        resource_kind=resource_kind,
        upstream_id=upstream_id,
        display_name=display_name.strip()[:200],
        created_by=created_by,
        source_call_id=source_call_id,
        status=ACTIVE,
        key_slot=key_slot,
    )
    db.add(row)
    await db.flush()
    return row


def rename(row: ProviderResource, display_name: str) -> None:
    row.display_name = display_name.strip()[:200]
    row.updated_at = utcnow_naive()


def tombstone(row: ProviderResource) -> None:
    now = utcnow_naive()
    row.status = DELETED
    row.updated_at = now
    row.deleted_at = now


def view(row: ProviderResource) -> dict:
    return {
        "id": row.id,
        "provider": row.provider,
        "kind": row.resource_kind,
        "upstream_id": row.upstream_id,
        "display_name": row.display_name,
        "created_by": row.created_by,
        "source_call_id": row.source_call_id,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "deleted_at": row.deleted_at.isoformat() if row.deleted_at else None,
    }


@dataclass(frozen=True)
class Reading:
    """What a provider says now about one resource that runs out: a date it lapses on, a prepaid
    balance it spends, or both, with the thresholds that call for the team's attention."""

    name: str = ""
    # The provider ended it for good (released, deleted): nothing renews or refills it now.
    ended: bool = False
    expires_at: datetime | None = None
    expires_label: str = "Expires"
    expires_warn_days: int = 7
    expired_text: str = "Expired"
    balance: Decimal | None = None
    balance_total: Decimal | None = None
    currency: str = "USD"
    balance_label: str = "Balance"
    balance_low_below: Decimal | None = None
    balance_empty_below: Decimal = Decimal(0)
    balance_empty_text: str = "Used up"


def alerts(reading: Reading, now: datetime) -> list[dict]:
    """The warnings a reading calls for: `danger` once it lapsed or its balance is used up, `warn`
    when it lapses within `expires_warn_days` or its balance is under `balance_low_below`. A balance
    that was never funded (no total) warns of nothing."""
    out: list[dict] = []
    if reading.expires_at is not None:
        left = reading.expires_at - now
        if left.total_seconds() <= 0:
            out.append({"level": "danger", "text": reading.expired_text})
        elif left.days < reading.expires_warn_days:
            days = left.days
            out.append({"level": "warn", "text": f"{reading.expires_label} "
                        + ("within a day" if days == 0 else f"in {days} day{'s' if days > 1 else ''}")})
    funded = reading.balance_total is not None and reading.balance_total > 0
    if reading.balance is not None and funded:
        if reading.balance < reading.balance_empty_below:
            out.append({"level": "danger", "text": f"{reading.balance_label}: {reading.balance_empty_text}"})
        elif reading.balance_low_below is not None and reading.balance < reading.balance_low_below:
            out.append({"level": "warn", "text": f"{reading.balance_label} low"})
    return out


def _cents(value: Decimal | None) -> str | None:
    """Shown to the cent; the alerts compare the exact amount."""
    return str(value.quantize(Decimal("0.01"))) if value is not None else None


def status_view(resource_id: int, reading: Reading, now: datetime) -> dict:
    return {
        "id": resource_id,
        "name": reading.name or None,
        "expires_at": reading.expires_at.isoformat() + "Z" if reading.expires_at else None,
        "expires_label": reading.expires_label,
        "balance": _cents(reading.balance),
        "balance_total": _cents(reading.balance_total),
        "currency": reading.currency,
        "balance_label": reading.balance_label,
        "alerts": alerts(reading, now),
        "error": None,
    }
