"""treg's sub-account at a provider for one team: the only writer of `TeamAccount` and
`TeamAccountEvent`.

See docs/context/architecture/team-accounts.md. Functions here never commit; the application use
case that opened the session does. A row is `opening` until its key is stored, `active` while it
serves the team, `closing` once the team is gone, `closed` when the provider has closed it.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Org, TeamAccount, TeamAccountEvent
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
    """Record the provider's id for the account while opening or closing it, so a later attempt
    can find it even if this one never finishes."""
    done = await db.execute(update(TeamAccount).where(
        TeamAccount.id == claim.row_id, TeamAccount.status.in_((OPENING, CLOSING)),
        TeamAccount.lease == claim.lease,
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
    """Let the next attempt to open or close it start at once, after one that failed without
    crashing."""
    await db.execute(update(TeamAccount).where(
        TeamAccount.id == claim.row_id, TeamAccount.status.in_((OPENING, CLOSING)),
        TeamAccount.lease == claim.lease,
    ).values(lease="", updated_at=utcnow_naive()))


async def of_gone_teams(db: AsyncSession, providers: list[str], *, limit: int) -> list[TeamAccount]:
    """Accounts at `providers` not yet closed whose team was deleted, the least recently tried
    first, so an account that keeps failing never holds the others back."""
    return list((await db.execute(select(TeamAccount).where(
        TeamAccount.provider.in_(providers), TeamAccount.status != CLOSED,
        ~exists().where(Org.id == TeamAccount.org_id),
    ).order_by(TeamAccount.updated_at, TeamAccount.id).limit(limit))).scalars().all())


async def claim_close(db: AsyncSession, row_id: int, *, now: datetime | None = None) -> Claim | None:
    """Take the right to close one account: it becomes `closing` under a new lease. None while
    another process holds the lease, or once it is closed."""
    now = now or utcnow_naive()
    lease = secrets.token_hex(16)
    taken = await db.execute(update(TeamAccount).where(
        TeamAccount.id == row_id, TeamAccount.status != CLOSED,
        (TeamAccount.lease == "") | (TeamAccount.updated_at < now - LEASE),
    ).values(status=CLOSING, lease=lease, updated_at=now,
             close_started_at=func.coalesce(TeamAccount.close_started_at, now)))
    if taken.rowcount != 1:
        return None
    row = (await db.execute(select(TeamAccount).where(TeamAccount.id == row_id))).scalars().one()
    return Claim(row.id, row.external_id, row.account_ref, lease)


async def mark_closed(db: AsyncSession, claim: Claim) -> bool:
    """The provider closed the account: forget its key. False when the lease was lost."""
    now = utcnow_naive()
    done = await db.execute(update(TeamAccount).where(
        TeamAccount.id == claim.row_id, TeamAccount.status == CLOSING, TeamAccount.lease == claim.lease,
    ).values(status=CLOSED, sealed_key="", lease="", closed_at=now, updated_at=now))
    return done.rowcount == 1


async def closes_failing_since(db: AsyncSession, before: datetime) -> int:
    """Accounts still not closed whose first attempt to close began before `before`."""
    return int((await db.execute(select(func.count()).select_from(TeamAccount).where(
        TeamAccount.status != CLOSED, TeamAccount.close_started_at < before,
    ))).scalar_one())


async def by_account_ref(db: AsyncSession, provider: str, account_ref: str) -> TeamAccount | None:
    """The account the provider knows as `account_ref`, in any state."""
    if not account_ref:
        return None
    return (await db.execute(select(TeamAccount).where(
        TeamAccount.provider == provider, TeamAccount.account_ref == account_ref,
    ).order_by(TeamAccount.id.desc()).limit(1))).scalars().first()


async def record_event(db: AsyncSession, *, provider: str, event_id: str, event_type: str,
                       org_id: int | None, account_ref: str, number_id: str) -> TeamAccountEvent:
    """Record one provider event. A delivery of an event already recorded fails on the unique
    constraint at this flush; the caller rolls back and treats it as done."""
    row = TeamAccountEvent(provider=provider, event_id=event_id, event_type=event_type, org_id=org_id,
                           account_ref=account_ref, number_id=number_id)
    db.add(row)
    await db.flush()
    return row


# How long one delivery may take to send an event's email before another may send it instead.
EMAIL_CLAIM = timedelta(minutes=5)


async def event(db: AsyncSession, provider: str, event_id: str) -> TeamAccountEvent | None:
    return (await db.execute(select(TeamAccountEvent).where(
        TeamAccountEvent.provider == provider, TeamAccountEvent.event_id == event_id,
    ))).scalars().one_or_none()


async def claim_email(db: AsyncSession, event_row_id: int, *, now: datetime | None = None) -> bool:
    """Take the right to send an event's email: not sent yet, and nobody else is sending it."""
    now = now or utcnow_naive()
    taken = await db.execute(update(TeamAccountEvent).where(
        TeamAccountEvent.id == event_row_id, TeamAccountEvent.emailed_at.is_(None),
        TeamAccountEvent.email_claimed_at.is_(None) | (TeamAccountEvent.email_claimed_at < now - EMAIL_CLAIM),
    ).values(email_claimed_at=now))
    return taken.rowcount == 1


async def event_emailed(db: AsyncSession, event_row_id: int) -> None:
    await db.execute(update(TeamAccountEvent).where(TeamAccountEvent.id == event_row_id)
                     .values(emailed_at=utcnow_naive()))


async def release_email(db: AsyncSession, event_row_id: int) -> None:
    """The email was not sent: the provider's next delivery of the event sends it."""
    await db.execute(update(TeamAccountEvent).where(
        TeamAccountEvent.id == event_row_id, TeamAccountEvent.emailed_at.is_(None),
    ).values(email_claimed_at=None))


async def sealed_keys(db: AsyncSession, *, after: int, limit: int) -> list[tuple[int, int, str]]:
    """(id, org_id, sealed_key) of the accounts holding a key, by id after `after`: what the
    credential re-seal jobs walk."""
    return [tuple(row) for row in (await db.execute(
        select(TeamAccount.id, TeamAccount.org_id, TeamAccount.sealed_key)
        .where(TeamAccount.id > after, TeamAccount.sealed_key != "")
        .order_by(TeamAccount.id).limit(limit))).all()]


async def replace_sealed_key(db: AsyncSession, row_id: int, old: str, new: str) -> bool:
    """Store `new` only if the key is still `old`: one replaced or closed meanwhile is left alone."""
    done = await db.execute(update(TeamAccount).where(
        TeamAccount.id == row_id, TeamAccount.sealed_key == old,
    ).values(sealed_key=new).execution_options(synchronize_session=False))
    return done.rowcount == 1


async def done_event_ids(db: AsyncSession, provider: str, event_ids: list[str],
                         emailed_types: tuple[str, ...]) -> set[str]:
    """The ids among `event_ids` recorded with nothing left to do: emailed, or naming no team, or of
    a type nobody is emailed about. One recorded whose email has not gone out is not done. Found by
    the (provider, event_id) unique index."""
    if not event_ids:
        return set()
    return set((await db.execute(select(TeamAccountEvent.event_id).where(
        TeamAccountEvent.provider == provider, TeamAccountEvent.event_id.in_(event_ids),
        TeamAccountEvent.emailed_at.is_not(None) | TeamAccountEvent.org_id.is_(None)
        | TeamAccountEvent.event_type.not_in(emailed_types),
    ))).scalars().all())


async def delete_events_before(db: AsyncSession, before: datetime, *, limit: int) -> int:
    """Delete up to `limit` events received before `before`, oldest first: one small batch, found
    by the `received_at` index."""
    # The ids first, then a delete by them: a delete over an `IN (subquery)` joins the whole table.
    ids = list((await db.execute(select(TeamAccountEvent.id).where(TeamAccountEvent.received_at < before)
                                 .order_by(TeamAccountEvent.received_at).limit(limit))).scalars())
    if not ids:
        return 0
    done = await db.execute(delete(TeamAccountEvent).where(TeamAccountEvent.id.in_(ids))
                            .execution_options(synchronize_session=False))
    return done.rowcount or 0
