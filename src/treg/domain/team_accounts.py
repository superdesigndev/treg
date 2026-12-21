"""treg's sub-account at a provider for one team: the only writer of `TeamAccount`.

See docs/context/architecture/team-accounts.md. Functions here never commit; the application use
case that opened the session does. A row is `opening` until its key is stored, `active` while it
serves the team, `closing` once the team is gone, `closed` when the provider has closed it.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import TeamAccount
from ..timeutil import utcnow_naive

OPENING = "opening"
ACTIVE = "active"
CLOSING = "closing"
CLOSED = "closed"

# How long one process may talk to the provider about an account before another may take over.
# Longer than the provider calls it makes (create, then rotate) plus sealing the key.
LEASE = timedelta(seconds=120)


@dataclass(frozen=True)
class Claim:
    """The right to open one account: the row, the id to give the provider, and the lease that
    must still be held to record the result."""

    row_id: int
    external_id: str
    account_ref: str
    lease: str


def external_id_for(org_id: int, attempt: int) -> str:
    return f"treg-{org_id}-{attempt}"


async def current(db: AsyncSession, org_id: int, provider: str) -> TeamAccount | None:
    """The team's account at `provider` that is not closed, if any."""
    return (await db.execute(select(TeamAccount).where(
        TeamAccount.org_id == org_id, TeamAccount.provider == provider,
        TeamAccount.status != CLOSED,
    ))).scalars().one_or_none()


async def claim(db: AsyncSession, org_id: int, provider: str, *, now: datetime | None = None) -> Claim | None:
    """Take the right to open the team's account: a new `opening` row, or an `opening` row whose
    lease has run out. None while another process holds the lease, or when the account is
    already open or closing. A concurrent first claim loses on the unique index when the caller
    flushes or commits."""
    now = now or utcnow_naive()
    lease = secrets.token_hex(16)
    row = await current(db, org_id, provider)
    if row is None:
        # Every account the team ever had at the provider counts: a closed id is never reused.
        attempt = 1 + int((await db.execute(select(func.count()).select_from(TeamAccount).where(
            TeamAccount.org_id == org_id, TeamAccount.provider == provider))).scalar_one())
        row = TeamAccount(org_id=org_id, provider=provider, external_id=external_id_for(org_id, attempt),
                          status=OPENING, lease=lease, created_at=now, updated_at=now)
        db.add(row)
        await db.flush()
        return Claim(row.id, row.external_id, row.account_ref, lease)
    if row.status != OPENING:
        return None
    taken = await db.execute(update(TeamAccount).where(
        TeamAccount.id == row.id, TeamAccount.status == OPENING,
        (TeamAccount.lease == "") | (TeamAccount.updated_at < now - LEASE),
    ).values(lease=lease, updated_at=now))
    if taken.rowcount != 1:
        return None
    return Claim(row.id, row.external_id, row.account_ref, lease)


async def note_account_ref(db: AsyncSession, claim: Claim, account_ref: str) -> bool:
    """Record the provider's id for the account while still opening it, so a later attempt can
    find it even if this one never stores the key."""
    done = await db.execute(update(TeamAccount).where(
        TeamAccount.id == claim.row_id, TeamAccount.status == OPENING, TeamAccount.lease == claim.lease,
    ).values(account_ref=account_ref, updated_at=utcnow_naive()))
    return done.rowcount == 1


async def activate(db: AsyncSession, claim: Claim, *, account_ref: str, sealed_key: str) -> bool:
    """Store the account's key and make it serve the team. False when the lease was lost."""
    done = await db.execute(update(TeamAccount).where(
        TeamAccount.id == claim.row_id, TeamAccount.status == OPENING, TeamAccount.lease == claim.lease,
    ).values(status=ACTIVE, account_ref=account_ref, sealed_key=sealed_key, lease="",
             updated_at=utcnow_naive()))
    return done.rowcount == 1


async def give_up(db: AsyncSession, claim: Claim) -> None:
    """Let the next call try at once, after an attempt that failed without crashing."""
    await db.execute(update(TeamAccount).where(
        TeamAccount.id == claim.row_id, TeamAccount.status == OPENING, TeamAccount.lease == claim.lease,
    ).values(lease="", updated_at=utcnow_naive()))
