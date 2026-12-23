"""Lifecycle email: `free_credit_used_up`, to the owner of a team that never bought credit, spent its
free credit and is being turned down for balance (docs/context/architecture/lifecycle-email.md).

Step 1 goes once a balance refusal is `SETTLE_S` old and still inside the run's lookback; step 2 goes
`REMINDER_S` after step 1 while the team is still in that state; nothing after. One person hears
each step once, whichever of their teams brought them in. Each send is claimed as a `LifecycleEmail`
row before Resend is asked, so a crash between the two never sends twice. Off while
`lifecycle_email_from` is empty.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from sqlalchemy import delete, exists, func, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import aliased

from .. import email as email_mod
from ..config import get_settings
from ..domain.identity import session as sess
from ..infra.db import read_session_maker, session_maker
from ..models import (
    ApiKeySpendDay, CallRecord, CreditBlock, Hold, LifecycleEmail, Membership, Org, User,
)

FLOW = "free_credit_used_up"
FREE_KINDS = ("promotional", "referral", "bonus", "campaign")
EMPTY_BELOW_MICRO = 50_000
LOOKBACK_S = 3 * 3600
SETTLE_S = 3600
REMINDER_S = 3 * 86400
REMINDER_LATE_S = 2 * 86400
REFUSED_SHOWN_S = 86400
CHUNK = 100
_STATEMENT_TIMEOUT_MS = 20_000
_UNSUBSCRIBE = "lifecycle-email-unsubscribe"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class Owner:
    org_id: int
    org_name: str
    user_id: int
    email: str


def unsubscribe_token(user_id: int) -> str:
    mac = hmac.new(sess.derived_key(_UNSUBSCRIBE), str(int(user_id)).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac[:18]).decode()


def unsubscribe_url(user_id: int) -> str:
    query = urlencode({"u": user_id, "t": unsubscribe_token(user_id)})
    return f"{get_settings().public_url.rstrip('/')}/email/unsubscribe?{query}"


def valid_unsubscribe(user_id: int, token: str) -> bool:
    return user_id > 0 and hmac.compare_digest(unsubscribe_token(user_id).encode(), token.encode())


async def turn_off(user_id: int, token: str) -> bool:
    """The one-click unsubscribe: stop every lifecycle email to this person. False for a link treg did
    not sign; turning off twice is still True."""
    if not valid_unsubscribe(user_id, token):
        return False
    async with session_maker() as db:
        await db.execute(update(User).where(User.id == user_id, User.lifecycle_email_off_at.is_(None))
                         .values(lifecycle_email_off_at=_now()))
        await db.commit()
    return True


async def erase_user(db, user_id: int) -> None:
    await db.execute(delete(LifecycleEmail).where(LifecycleEmail.user_id == user_id))


def _api_key(sender: str) -> str:
    s = get_settings()
    if s.updates_resend_api_key:
        return s.updates_resend_api_key
    domain = sender.rsplit("@", 1)[-1].strip(" >").lower()
    return s.resend_api_key if domain == "treg.to" else ""


async def _bounded(db) -> None:
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text(f"SET LOCAL statement_timeout = {_STATEMENT_TIMEOUT_MS}"))


def _had_free_credit():
    return exists().where(CreditBlock.org_id == Org.id, CreditBlock.kind.in_(FREE_KINDS))


def _bought():
    return exists().where(CreditBlock.org_id == Org.id, CreditBlock.kind == "purchased")


def _out_of_free_credit():
    """The balance alone first: it rules out most teams before any is asked for its allowance
    hold, which holds credit the balance column no longer shows."""
    in_allowance = func.coalesce(select(func.sum(Hold.amount_micro)).where(
        Hold.org_id == Org.id, Hold.allowance.is_(True)).scalar_subquery(), 0)
    return [Org.balance_micro < EMPTY_BELOW_MICRO,
            Org.balance_micro + in_allowance < EMPTY_BELOW_MICRO,
            Org.suspended.is_(False), Org.demo.is_(False), _had_free_credit(), ~_bought()]


def _reachable():
    return [User.email_verified_at.is_not(None), User.suspended.is_(False), User.demo.is_(False),
            User.is_superadmin.is_(False), User.lifecycle_email_off_at.is_(None)]


async def _owners(db, org_ids: list[int]) -> list[Owner]:
    """Each team's first owner, when that person can be emailed."""
    rows = (await db.execute(
        select(Membership.org_id, Org.name, Org.slug, User.id, User.email)
        .join(User, User.id == Membership.user_id).join(Org, Org.id == Membership.org_id)
        .where(Membership.org_id.in_(org_ids), Membership.role == "owner", *_reachable())
        .order_by(Membership.org_id, Membership.id)
    )).all()
    first: dict[int, Owner] = {}
    for org_id, name, slug, user_id, address in rows:
        first.setdefault(org_id, Owner(org_id, name or slug or "", user_id, address))
    return list(first.values())


async def _refused_teams(now: datetime, lookback_s: int, page: int) -> list[Owner]:
    """Owners of teams out of free credit refused for balance between `lookback_s` and `SETTLE_S`
    ago, read from the replica: the teams first, then their refusals `CHUNK` teams per statement,
    because each probe walks that team's calls in the window."""
    since, settled = now - timedelta(seconds=lookback_s), now - timedelta(seconds=SETTLE_S)
    refused = exists().where(CallRecord.org_id == Org.id, CallRecord.created_at >= since,
                             CallRecord.created_at <= settled, CallRecord.status_code == 402,
                             CallRecord.refused_by == "balance")
    found: list[Owner] = []
    async with read_session_maker() as db:
        teams: list[int] = []
        while True:
            await _bounded(db)
            ids = (await db.execute(
                select(Org.id).where(Org.id > (teams[-1] if teams else 0), *_out_of_free_credit())
                .order_by(Org.id).limit(page)
            )).scalars().all()
            await db.commit()
            teams += ids
            if len(ids) < page:
                break
        for start in range(0, len(teams), CHUNK):
            await _bounded(db)
            ids = (await db.execute(
                select(Org.id).where(Org.id.in_(teams[start:start + CHUNK]), refused)
            )).scalars().all()
            if ids:
                found += await _owners(db, list(ids))
            await db.commit()
    return found


async def _still_eligible(db, owner: Owner) -> bool:
    """The send-time check on the primary: the team is still out of free credit and unpaid, and its
    owner can still be emailed."""
    return bool((await db.execute(
        select(func.count()).select_from(Org).join(Membership, Membership.org_id == Org.id)
        .join(User, User.id == Membership.user_id)
        .where(Org.id == owner.org_id, User.id == owner.user_id, Membership.role == "owner",
               *_out_of_free_credit(), *_reachable())
    )).scalar())


async def _usage(org_id: int, *, now: datetime, refused_since: datetime) -> email_mod.FreeCreditUse:
    """Totals of what the team's free credit covered, from the spend rollup, and its balance refusals
    since `refused_since`. Never which tools: the email says how much, not what for."""
    async with read_session_maker() as db:
        await _bounded(db)
        spent, calls, days = (await db.execute(
            select(func.coalesce(func.sum(ApiKeySpendDay.spent_micro), 0),
                   func.coalesce(func.sum(ApiKeySpendDay.charges), 0),
                   func.count(func.distinct(ApiKeySpendDay.day)))
            .where(ApiKeySpendDay.org_id == org_id, ApiKeySpendDay.spent_micro > 0)
        )).one()
        free_micro = (await db.execute(
            select(func.coalesce(func.sum(CreditBlock.amount_micro), 0))
            .where(CreditBlock.org_id == org_id, CreditBlock.kind.in_(FREE_KINDS))
        )).scalar()
        refused = (await db.execute(
            select(func.count()).select_from(CallRecord)
            .where(CallRecord.org_id == org_id, CallRecord.created_at >= refused_since,
                   CallRecord.created_at <= now, CallRecord.status_code == 402,
                   CallRecord.refused_by == "balance")
        )).scalar()
        await db.commit()
    spent, calls = int(spent or 0), int(calls or 0)
    topup_usd = get_settings().topup_min_usd
    return email_mod.FreeCreditUse(
        free_micro=int(free_micro or 0), calls=calls, active_days=int(days or 0), refused=int(refused or 0),
        topup_usd=topup_usd, calls_per_topup=topup_usd * 1_000_000 * calls // spent if spent > 0 else 0)


async def _claim(owner: Owner, step: int) -> int | None:
    async with session_maker() as db:
        if not await _still_eligible(db, owner):
            await db.commit()
            return None
        row = LifecycleEmail(user_id=owner.user_id, org_id=owner.org_id, flow=FLOW, step=step)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return None
        return row.id


async def _send(owner: Owner, step: int, *, now: datetime, sender: str, key: str) -> str:
    """'sent', 'failed' or 'skipped' for one step to one owner. Everything the email needs is read
    before the claim, so a claim is never left behind by anything but the send itself."""
    try:
        use = await _usage(owner.org_id, now=now,
                           refused_since=now - timedelta(seconds=REFUSED_SHOWN_S if step == 1 else REMINDER_S))
    except SQLAlchemyError as exc:
        print(f"[lifecycle] usage of team {owner.org_id} unreadable: {type(exc).__name__}: {exc}")
        return "failed"
    claim = await _claim(owner, step)
    if claim is None:
        return "skipped"
    message_id = await email_mod.send_free_credit_used_up(
        owner.email, owner.org_name, use, step=step, unsubscribe_url=unsubscribe_url(owner.user_id),
        sender=sender, reply_to=get_settings().lifecycle_email_reply_to, api_key=key,
        idempotency_key=f"lifecycle/{FLOW}/{step}/{owner.user_id}")
    async with session_maker() as db:
        if message_id is None:
            await db.execute(delete(LifecycleEmail).where(LifecycleEmail.id == claim))
        else:
            await db.execute(update(LifecycleEmail).where(LifecycleEmail.id == claim)
                             .values(message_id=message_id))
        await db.commit()
    return "failed" if message_id is None else "sent"


async def _first_steps(now: datetime, lookback_s: int, page: int) -> list[Owner]:
    owners = await _refused_teams(now, lookback_s, page)
    async with session_maker() as db:
        told = set((await db.execute(
            select(LifecycleEmail.user_id).where(LifecycleEmail.flow == FLOW, LifecycleEmail.step == 1,
                                                 LifecycleEmail.user_id.in_([o.user_id for o in owners]))
        )).scalars().all()) if owners else set()
        await db.commit()
    out: dict[int, Owner] = {}
    for o in owners:
        if o.user_id not in told:
            out.setdefault(o.user_id, o)
    return list(out.values())


async def _reminders(now: datetime) -> list[Owner]:
    later = aliased(LifecycleEmail)
    second = exists().where(later.user_id == LifecycleEmail.user_id, later.flow == FLOW, later.step == 2)
    async with session_maker() as db:
        rows = (await db.execute(
            select(LifecycleEmail.org_id, Org.name, Org.slug, User.id, User.email)
            .join(User, User.id == LifecycleEmail.user_id).join(Org, Org.id == LifecycleEmail.org_id)
            .where(LifecycleEmail.flow == FLOW, LifecycleEmail.step == 1,
                   LifecycleEmail.message_id.is_not(None),
                   LifecycleEmail.created_at <= now - timedelta(seconds=REMINDER_S),
                   LifecycleEmail.created_at > now - timedelta(seconds=REMINDER_S + REMINDER_LATE_S), ~second)
        )).all()
        await db.commit()
    return [Owner(org_id, name or slug or "", user_id, address) for org_id, name, slug, user_id, address in rows]


async def run(*, now: datetime | None = None, limit: int = 200, lookback_s: int = LOOKBACK_S,
              page: int = 500) -> dict:
    """Send what is due, at most `limit` emails this run; returns the counts per step. A run every
    hour sees each refusal twice with the default lookback; a longer one catches up a backlog."""
    s = get_settings()
    out = {"step1": {"sent": 0, "failed": 0, "skipped": 0}, "step2": {"sent": 0, "failed": 0, "skipped": 0}}
    sender = s.lifecycle_email_from
    key = _api_key(sender) if sender else ""
    if not key:
        return out
    now = now or _now()
    budget = limit
    for step, owners in ((2, await _reminders(now)), (1, await _first_steps(now, lookback_s, page))):
        for owner in owners:
            if budget <= 0:
                return out
            result = await _send(owner, step, now=now, sender=sender, key=key)
            out[f"step{step}"][result] += 1
            budget -= result != "skipped"
    return out
