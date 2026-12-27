"""Lifecycle email (docs/context/architecture/lifecycle-email.md): `free_credit_used_up`, to the owner
of a team that never bought credit, spent its free credit and is being turned down for balance; and
`balance_refused`, to the owner of a paying team with a saved card and auto top-up off (`run_refused`);
and `second_day`, to the owner of a new team that called on one day only (`run_second_day`).

`free_credit_used_up`: step 1 goes once a balance refusal is `SETTLE_S` old and still inside the run's lookback; step 2 goes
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

from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import aliased

from .. import email as email_mod
from ..config import get_settings
from ..domain.catalog.store import load as load_catalog
from ..domain.identity import session as sess
from ..domain.identity.access import is_blocked_email
from ..infra.db import read_session_maker, session_maker
from ..models import (
    ApiKeySpendDay, CallRecord, CallUsageDay, CreditBlock, Hold, LifecycleEmail, Membership, Org, User,
)

FLOW = "free_credit_used_up"
REFUSED_FLOW = "balance_refused"
REFUSED_SPACING_S = 48 * 3600
REFUSED_MAX_UNANSWERED = 5
_ROUTE_ATTEMPTS = 10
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


def _balance():
    """The team's credit, with what its allowance hold took out of the balance column."""
    return Org.balance_micro + func.coalesce(select(func.sum(Hold.amount_micro)).where(
        Hold.org_id == Org.id, Hold.allowance.is_(True)).scalar_subquery(), 0)


def _empty():
    """The balance column alone first: it rules out most teams before any is asked for its
    allowance hold."""
    return [Org.balance_micro < EMPTY_BELOW_MICRO, _balance() < EMPTY_BELOW_MICRO,
            Org.suspended.is_(False), Org.demo.is_(False)]


def _out_of_free_credit():
    return [*_empty(), _had_free_credit(), ~_bought()]


def _card_idle():
    """A paying team out of credit with a saved card and auto top-up off by its own choice: any
    `autotopup_disabled_reason` means something else switched it off."""
    return [*_empty(), Org.stripe_default_pm.is_not(None), Org.autotopup_enabled.is_(False),
            or_(Org.autotopup_disabled_reason.is_(None), Org.autotopup_disabled_reason == ""), _bought()]


def _reachable():
    return [User.email_verified_at.is_not(None), User.suspended.is_(False), User.demo.is_(False),
            User.is_superadmin.is_(False), User.lifecycle_email_off_at.is_(None)]


async def _first_owners(db, org_ids: list[int], *, only=()) -> list[Owner]:
    """`_owners`, but a team whose first owner cannot be emailed has none: the email is not passed on
    to the next owner."""
    first = (select(func.min(Membership.id)).where(Membership.org_id.in_(org_ids), Membership.role == "owner")
             .group_by(Membership.org_id))
    return await _owners(db, org_ids, only=(Membership.id.in_(first), *only))


async def _owners(db, org_ids: list[int], *, only=()) -> list[Owner]:
    """Each team's first owner among those who can be emailed."""
    rows = (await db.execute(
        select(Membership.org_id, Org.name, Org.slug, User.id, User.email)
        .join(User, User.id == Membership.user_id).join(Org, Org.id == Membership.org_id)
        .where(Membership.org_id.in_(org_ids), Membership.role == "owner", *_reachable(), *only)
        .order_by(Membership.org_id, Membership.id)
    )).all()
    first: dict[int, Owner] = {}
    for org_id, name, slug, user_id, address in rows:
        first.setdefault(org_id, Owner(org_id, name or slug or "", user_id, address))
    return list(first.values())


async def _refused_teams(now: datetime, lookback_s: int, page: int, *, state=_out_of_free_credit,
                         only=(), owners=_owners) -> list[Owner]:
    """Owners of teams in `state` refused for balance between `lookback_s` and `SETTLE_S`
    ago, read from the replica: the teams first, then their refusals `CHUNK` teams per statement,
    because each probe walks that team's calls in the window."""
    since, settled = now - timedelta(seconds=lookback_s), now - timedelta(seconds=SETTLE_S)
    refused = exists().where(CallRecord.org_id == Org.id, CallRecord.created_at >= since,
                             CallRecord.created_at <= settled, CallRecord.status_code == 402,
                             CallRecord.refused_by == "balance", *only)
    found: list[Owner] = []
    async with read_session_maker() as db:
        teams: list[int] = []
        while True:
            await _bounded(db)
            ids = (await db.execute(
                select(Org.id).where(Org.id > (teams[-1] if teams else 0), *state())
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
                found += await owners(db, list(ids))
            await db.commit()
    return found


async def _still_eligible(db, owner: Owner, *, state=_out_of_free_credit) -> bool:
    """The send-time check on the primary: the team is still in `state`, and its owner can still be
    emailed."""
    return bool((await db.execute(
        select(func.count()).select_from(Org).join(Membership, Membership.org_id == Org.id)
        .join(User, User.id == Membership.user_id)
        .where(Org.id == owner.org_id, User.id == owner.user_id, Membership.role == "owner",
               *state(), *_reachable())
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
    return await _record(claim, message_id)


async def _record(claim: int, message_id: str | None) -> str:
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


def _told(now: datetime):
    return [LifecycleEmail.flow == REFUSED_FLOW,
            LifecycleEmail.created_at > now - timedelta(seconds=REFUSED_SPACING_S)]


async def _stopped(db, owners: list[Owner]) -> set[int]:
    """Teams that got `REFUSED_MAX_UNANSWERED` emails, whoever read them, since the team last added
    credit or agreed to auto top-up."""
    topped_up = exists().where(CreditBlock.org_id == LifecycleEmail.org_id, CreditBlock.kind == "purchased",
                               CreditBlock.created_at >= LifecycleEmail.created_at)
    return set((await db.execute(
        select(LifecycleEmail.org_id).join(Org, Org.id == LifecycleEmail.org_id)
        .where(LifecycleEmail.flow == REFUSED_FLOW, LifecycleEmail.org_id.in_([o.org_id for o in owners]), ~topped_up,
               or_(Org.autotopup_consented_at.is_(None), Org.autotopup_consented_at < LifecycleEmail.created_at))
        .group_by(LifecycleEmail.org_id)
        .having(func.count() >= REFUSED_MAX_UNANSWERED)
    )).scalars().all())


async def _claim_refused(owner: Owner, now: datetime) -> tuple[int, int] | None:
    """(row id, step) for one `balance_refused` email, or None when the team left the state
    or its owner was told less than `REFUSED_SPACING_S` ago or often enough (`_stopped`). The step counts a person's emails of
    this flow, so of two runs at once the unique row lets one through."""
    async with session_maker() as db:
        told = (await db.execute(select(LifecycleEmail.id).where(
            *_told(now), LifecycleEmail.org_id == owner.org_id).limit(1))).first()
        if told or await _stopped(db, [owner]) or not await _still_eligible(db, owner, state=_card_idle):
            await db.commit()
            return None
        step = 1 + int((await db.execute(select(func.max(LifecycleEmail.step)).where(
            LifecycleEmail.user_id == owner.user_id, LifecycleEmail.flow == REFUSED_FLOW))).scalar() or 0)
        row = LifecycleEmail(user_id=owner.user_id, org_id=owner.org_id, flow=REFUSED_FLOW, step=step)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return None
        return row.id, step


def _low_balance():
    """The caller's own call was refused because the balance is low. `refused_by = 'balance'` covers
    every 402, a caller's own cost ceiling included, so the stored refusal is read; a routed call
    stores none, and the attempt that ended it (`{call_ref}:r<n>`) does. The attempt is found by its
    unique `call_ref` alone: a team condition too makes Postgres read that team's whole index."""
    attempt = aliased(CallRecord)
    ended = exists().where(attempt.call_ref.in_([CallRecord.call_ref + f":r{n}" for n in range(_ROUTE_ATTEMPTS)]),
                           attempt.refused_by == "balance",
                           attempt.error_response.like("%insufficient_balance%"))
    return (CallRecord.call_ref.not_like("%:%"),
            or_(CallRecord.error_response.like("%insufficient_balance%"),
                and_(CallRecord.credential_tier == "routed", ended)))


async def run_refused(*, now: datetime | None = None, limit: int = 200, lookback_s: int = LOOKBACK_S,
                      page: int = 500, dry_run: bool = False) -> dict:
    """Tell the owner of each paying team that is refused for balance while its saved card is idle,
    once per `REFUSED_SPACING_S` and `REFUSED_MAX_UNANSWERED` times while the team changes nothing. Off until `lifecycle_balance_refused_enabled`; `dry_run` counts who
    would be told, on or off, and writes and sends nothing."""
    s = get_settings()
    sender = s.lifecycle_email_from
    key = _api_key(sender) if sender and s.lifecycle_balance_refused_enabled else ""
    out = {"sent": 0, "failed": 0, "skipped": 0}
    if not (key or dry_run):
        return out
    now = now or _now()
    owners = await _refused_teams(now, lookback_s, page, state=_card_idle, only=_low_balance(),
                                  owners=_first_owners)
    async with session_maker() as db:
        told = set((await db.execute(select(LifecycleEmail.org_id).where(*_told(now)))).scalars().all())
        if owners:
            told |= await _stopped(db, owners)
        await db.commit()
    due = [o for o in owners if o.org_id not in told]
    if dry_run:
        return {"dry_run": True, "refused": len(owners), "would_email": len(due)}
    for owner in due:
        if out["sent"] + out["failed"] >= limit:
            break
        claimed = await _claim_refused(owner, now)
        if claimed is None:
            out["skipped"] += 1
            continue
        claim, step = claimed
        message_id = await email_mod.send_balance_refused(
            owner.email, owner.org_name, unsubscribe_url=unsubscribe_url(owner.user_id),
            sender=sender, reply_to=s.lifecycle_email_reply_to, api_key=key,
            idempotency_key=f"lifecycle/{REFUSED_FLOW}/{step}/{owner.user_id}/{owner.org_id}")
        out[await _record(claim, message_id)] += 1
    return out


SECOND_DAY_FLOW = "second_day"
COMPARISON_STEP, EMAIL_STEP = 0, 1
SECOND_DAY_WAIT = timedelta(days=2)   # "two days ago" in the text
RECENT_S = 7 * 86400
MEASURED_DAYS = 7
NEW_TEAM_S = 10 * 86400
_DAY = timedelta(days=1)


def second_day_group(org_id: int, email_percent: int, comparison_percent: int) -> str:
    """'comparison' (never emailed), 'email' or 'outside', from a hash of the team id. The two shares are
    taken from opposite ends, the comparison first."""
    bucket = int.from_bytes(hashlib.sha256(f"new-team-email:{org_id}".encode()).digest()[:8], "big") % 100
    if bucket < comparison_percent:
        return "comparison"
    return "email" if bucket >= 100 - email_percent else "outside"


def _quarter(at: datetime) -> datetime:
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def _due(last_call: datetime, now: datetime) -> bool:
    """Two whole days later, in the same quarter of an hour. Every time zone's midnight falls on a quarter
    hour, so no reader's date changed in the odd minutes: "two days ago" is true for all of them."""
    then = now - SECOND_DAY_WAIT
    return last_call <= then and _quarter(last_call) == _quarter(then)


def _credit_left():
    """A team that had an answer, never paid and holds nine tenths of its free credit. A team
    without signup credit is out."""
    given = select(func.sum(CreditBlock.amount_micro)).where(
        CreditBlock.org_id == Org.id, CreditBlock.kind.in_(FREE_KINDS)).scalar_subquery()
    return [Org.suspended.is_(False), Org.demo.is_(False), Org.first_call_at.is_not(None), ~_bought(),
            exists().where(CreditBlock.org_id == Org.id, CreditBlock.kind.in_(("promotional", "campaign"))),
            _balance() * 10 >= given * 9]


def _no_other_team():
    """The owner has no other team that called, bought credit or was suspended."""
    member, team = aliased(Membership), aliased(Org)
    return ~exists().where(
        member.user_id == User.id, member.role == "owner", member.org_id != Org.id, team.id == member.org_id,
        or_(team.suspended.is_(True), team.first_call_at.is_not(None),
            exists().where(CreditBlock.org_id == team.id, CreditBlock.kind == "purchased")))


def _heard(now: datetime):
    """This email before, or any lifecycle email lately. A comparison row counts like an email, so both
    groups lose the same people."""
    return or_(LifecycleEmail.flow == SECOND_DAY_FLOW, LifecycleEmail.created_at > now - timedelta(seconds=RECENT_S))


async def _one_day_teams(now: datetime, start: datetime) -> list[tuple[Owner, datetime]]:
    """New teams whose only day of calls ended between `start` and `SECOND_DAY_WAIT` ago, with the time of
    that last call, one team per person, from the replica. The recent teams come first, from the end of the
    primary key and by their own columns; the rest is asked `CHUNK` teams per statement."""
    end = now - SECOND_DAY_WAIT
    older = (select(Org.id).where(Org.created_at < now - timedelta(seconds=NEW_TEAM_S))
             .order_by(Org.id.desc()).limit(1).scalar_subquery())
    found: dict[int, tuple[Owner, datetime]] = {}
    async with read_session_maker() as db:
        await _bounded(db)
        ids = (await db.execute(
            select(Org.id).where(Org.id > func.coalesce(older, 0), Org.first_call_at >= start - _DAY,
                                 Org.first_call_at <= end + _DAY, Org.suspended.is_(False), Org.demo.is_(False))
            .order_by(Org.id)
        )).scalars().all()
        await db.commit()
        for at in range(0, len(ids), CHUNK):
            await _bounded(db)
            rows = (await db.execute(
                select(Org.id, Org.first_call_at, func.min(CallUsageDay.day), func.max(CallUsageDay.last_at))
                .join(CallUsageDay, CallUsageDay.org_id == Org.id)
                .where(Org.id.in_(ids[at:at + CHUNK]), *_credit_left()).group_by(Org.id, Org.first_call_at)
                .having(func.min(CallUsageDay.day) == func.max(CallUsageDay.day))
            )).all()
            last_call = {org_id: last for org_id, first, day, last in rows
                         if start <= last <= end and first.strftime("%Y-%m-%d") == day}
            owners = await _first_owners(db, list(last_call), only=(
                _no_other_team(), ~exists().where(LifecycleEmail.user_id == User.id, _heard(now)))) if last_call else []
            for owner in owners:
                if not is_blocked_email(owner.email):
                    found.setdefault(owner.user_id, (owner, last_call[owner.org_id]))
            await db.commit()
    return list(found.values())


_KINDS = {platform: kind for kind, platforms in {
    "people": "people",
    "companies": "companies crunchbase",
    "web": "web",
    "search": "google bing yahoo duckduckgo",
    "social": "x tiktok instagram youtube linkedin facebook reddit threads douyin weibo bilibili kuaishou "
              "xiaohongshu zhihu pinterest snapchat bluesky telegram lemon8 creators shortform truthsocial mastodon",
    "video": "video-gen",
    "image": "image-gen",
    "audio": "voice-gen music-gen",
    "markets": "stocks crypto markets",
    "shops": "amazon walmart ebay tiktok-shop taobao jd etsy lazada home-depot",
    "places": "places yelp tripadvisor apple-maps",
    "ads": "ads",
    "apps": "app-store google-play",
    "jobs": "jobs indeed remoteok weworkremotely",
    "ai_answers": "ai-search",
}.items() for platform in platforms.split()}


def _kind(endpoint_id: str) -> str | None:
    """The kind of job of a catalog tool that reads public data or makes media; None for any other tool,
    the team's own included."""
    row = load_catalog().by_id.get(endpoint_id)
    if row is None or row["kind"] not in ("data", "routed") or row["scope"] == "own_account":
        return None
    if row["platform"] in ("meta-ads", "tiktok-ads") and row["domain"] == "library":
        return "ads"
    return _KINDS.get(row["platform"])


async def _since_last_call(owner: Owner, last_call: datetime) -> tuple[bool, str | None]:
    """Whether the team called again, and the kind of tool it was using at `last_call`: only if that kind was
    also charged that day (the proof that it answered) and the owner made every call of the day, because the email
    must not tell one member what another one did."""
    async with read_session_maker() as db:
        await _bounded(db)
        again = (await db.execute(select(CallRecord.id).where(
            CallRecord.org_id == owner.org_id, CallRecord.created_at > last_call).limit(1))).first()
        used = (await db.execute(select(CallUsageDay.user_email, CallUsageDay.tool_name, CallUsageDay.last_at).where(
            CallUsageDay.org_id == owner.org_id, CallUsageDay.day == last_call.strftime("%Y-%m-%d")))).all()
        charges = (await db.execute(
            select(ApiKeySpendDay.endpoint_id, func.sum(ApiKeySpendDay.charges))
            .where(ApiKeySpendDay.org_id == owner.org_id, ApiKeySpendDay.day == last_call.strftime("%Y-%m-%d"))
            .group_by(ApiKeySpendDay.endpoint_id))).all()
        await db.commit()
    if any(caller != owner.email for caller, _, _ in used):
        return again is not None, None
    last = {_kind(tool) for _, tool, at in used if at >= _quarter(last_call)}
    charged: dict[str, int] = {}
    for endpoint_id, count in charges:
        kind = _kind(endpoint_id)
        if kind and kind in last:
            charged[kind] = charged.get(kind, 0) + int(count)
    return again is not None, min(charged, key=lambda kind: (-charged[kind], kind)) if charged else None


async def _claim_second_day(owner: Owner, step: int, now: datetime) -> int | None:
    """The send-time check on the primary, and the row, for either group."""
    async with session_maker() as db:
        heard = (await db.execute(select(LifecycleEmail.id).where(
            LifecycleEmail.user_id == owner.user_id, _heard(now)).limit(1))).first()
        if heard or not await _still_eligible(db, owner, state=lambda: [*_credit_left(), _no_other_team()]):
            await db.commit()
            return None
        row = LifecycleEmail(user_id=owner.user_id, org_id=owner.org_id, flow=SECOND_DAY_FLOW, step=step,
                             created_at=now)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return None
        return row.id


async def run_second_day(*, now: datetime | None = None, limit: int = 200, dry_run: bool = False) -> dict:
    """Email the owners whose team is in the 'email' group and record those in 'comparison', at the same
    moment and after the same checks. Off, and recording nothing, until `lifecycle_second_day_enabled`.
    `dry_run` counts, on or off, the teams whose moment fell in the last 24 hours, and writes nothing."""
    s = get_settings()
    shares = s.lifecycle_second_day_email_percent, s.lifecycle_second_day_comparison_percent
    clock = (lambda: now) if now else _now
    if dry_run:
        counts = {"dry_run": True, "due_in_a_day": 0, "email": 0, "comparison": 0, "outside": 0}
        for owner, _ in await _one_day_teams(clock(), clock() - SECOND_DAY_WAIT - _DAY):
            counts["due_in_a_day"] += 1
            counts[second_day_group(owner.org_id, *shares)] += 1
        return counts
    out = {"sent": 0, "failed": 0, "skipped": 0, "comparison": 0}
    sender = s.lifecycle_email_from
    key = _api_key(sender) if sender and s.lifecycle_second_day_enabled else ""
    if not key:
        return out
    for owner, last_call in await _one_day_teams(clock(), _quarter(clock() - SECOND_DAY_WAIT)):
        group = second_day_group(owner.org_id, *shares)
        if group == "outside":
            continue
        if out["sent"] + out["failed"] >= limit:
            break
        again, job = await _since_last_call(owner, last_call)
        at = clock()
        claim = None if again or not _due(last_call, at) else await _claim_second_day(
            owner, EMAIL_STEP if group == "email" else COMPARISON_STEP, at)
        if claim is None:
            out["skipped"] += 1
        elif group == "comparison":
            out["comparison"] += 1
        else:
            message_id = await email_mod.send_second_day(
                owner.email, job, unsubscribe_url=unsubscribe_url(owner.user_id), sender=sender,
                reply_to=s.lifecycle_email_reply_to, api_key=key,
                idempotency_key=f"lifecycle/{SECOND_DAY_FLOW}/{EMAIL_STEP}/{owner.user_id}")
            if message_id is None:   # the row stays: the team counts in its group, and is not tried again
                out["failed"] += 1
            else:
                out[await _record(claim, message_id)] += 1
    return out


async def second_day_results(*, now: datetime | None = None) -> dict:
    """How many teams of each group came back: called on the UTC day they were recorded (they had not yet
    that day) or on one of the `MEASURED_DAYS` after it. Groups are compared inside each week of recording, and
    the weeks combined by size (Mantel-Haenszel), so a change in who signs up does not read as an effect.
    Every recorded team counts, one whose email was refused included."""
    now = now or _now()
    before = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=MEASURED_DAYS)
    weeks: dict[str, dict[int, list[int]]] = {}   # week -> step -> [teams, came back]
    not_accepted = 0
    async with read_session_maker() as db:
        await _bounded(db)
        rows = (await db.execute(
            select(LifecycleEmail.step, LifecycleEmail.org_id, LifecycleEmail.created_at, LifecycleEmail.message_id)
            .where(LifecycleEmail.flow == SECOND_DAY_FLOW, LifecycleEmail.created_at < before)
            .order_by(LifecycleEmail.id))).all()
        await db.commit()
        for at in range(0, len(rows), CHUNK):
            chunk = rows[at:at + CHUNK]
            await _bounded(db)
            days: dict[int, set[str]] = {}
            for org_id, day in (await db.execute(
                select(CallUsageDay.org_id, CallUsageDay.day).distinct()
                .where(CallUsageDay.org_id.in_([r.org_id for r in chunk]),
                       CallUsageDay.day >= min(r.created_at for r in chunk).strftime("%Y-%m-%d")))).all():
                days.setdefault(org_id, set()).add(day)
            await db.commit()
            for r in chunk:
                first, last = (d.strftime("%Y-%m-%d") for d in (r.created_at, r.created_at + MEASURED_DAYS * _DAY))
                year, week, _ = r.created_at.isocalendar()
                tally = weeks.setdefault(f"{year}-W{week:02}", {EMAIL_STEP: [0, 0], COMPARISON_STEP: [0, 0]})[r.step]
                tally[0] += 1
                tally[1] += any(first <= day <= last for day in days.get(r.org_id, ()))
                not_accepted += r.step == EMAIL_STEP and r.message_id is None
    out, total, weight = [], 0.0, 0.0
    for name, groups in sorted(weeks.items()):
        (emailed, back), (compared, back_alone) = groups[EMAIL_STEP], groups[COMPARISON_STEP]
        points = None
        if emailed and compared:
            points = 100 * (back / emailed - back_alone / compared)
            size = emailed * compared / (emailed + compared)
            total, weight = total + size * points, weight + size
        out.append({"week": name, "email": {"teams": emailed, "came_back": back},
                    "comparison": {"teams": compared, "came_back": back_alone},
                    "difference_points": None if points is None else round(points, 1)})
    return {"weeks": out, "difference_points": round(total / weight, 1) if weight else None,
            "email_not_accepted": not_accepted}
