"""Identity eligibility for the one-time signup gift, and the promo campaigns that can replace its
amount. Money is moved by the application."""
import re
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import get_settings
from ...models import Membership, Org, PromoCampaign, SignupPromoClaim, User
from ...timeutil import utcnow_naive
from .access import norm_email

# Providers that deliver every dot variant of a local part to one mailbox.
_DOTLESS_DOMAINS = {"gmail.com": "gmail.com", "googlemail.com": "gmail.com"}


def promo_inbox(email: str) -> str:
    """The mailbox an address delivers to, as far as the signup gift is concerned.

    Starts from the login identity (`norm_email`: lowercased, trailing domain dots dropped), then
    drops `+tag` subaddressing for every domain and ignores Gmail's dots, so aliases of one inbox
    share a single gift. Each alias remains its own login; only the gift is shared.
    """
    local, _, domain = norm_email(email).rpartition("@")
    local = local.split("+", 1)[0]
    if domain in _DOTLESS_DOMAINS:
        local, domain = local.replace(".", ""), _DOTLESS_DOMAINS[domain]
    return f"{local}@{domain}"


def _eligible(user_id: int) -> tuple:
    return (
        User.id == user_id,
        User.email_verified_at.is_not(None),
        User.signup_promo_available.is_(True),
        User.suspended.is_(False),
        User.demo.is_(False),
    )


async def signup_promo_email(db: AsyncSession, user_id: int) -> str | None:
    """The address of a user who could claim the gift right now, else None. Read-only: the claim
    below stays the only guard, so a concurrent claim between the two is still refused there."""
    return (await db.execute(select(User.email).where(*_eligible(user_id)))).scalar_one_or_none()


async def claim_signup_promo(db: AsyncSession, user_id: int) -> bool:
    """Stage a single claim per user and per inbox, across all teams, processes and retries.

    The caller commits with the grant. A user whose inbox was already claimed through another
    alias loses its own eligibility too, so it never gets a second try.
    """
    result = await db.execute(
        update(User).where(*_eligible(user_id)).values(signup_promo_available=False).returning(User.email)
    )
    email = result.scalar_one_or_none()
    if email is None:
        return False
    insert = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
    claimed = await db.execute(
        insert(SignupPromoClaim)
        .values(inbox=promo_inbox(email), user_id=user_id, created_at=utcnow_naive())
        .on_conflict_do_nothing(index_elements=[SignupPromoClaim.inbox])
    )
    return claimed.rowcount == 1


SIGNUP_CREDIT_GRANTED = "granted"
SIGNUP_CREDIT_WITHHELD = "withheld"
SIGNUP_CREDIT_PENDING = "pending"
SIGNUP_CREDIT_WITHHELD_NOTE = (
    "No signup credit was added to this account. Add credit with `treg topup` or on the team's "
    "Billing tab, or write to dev@treg.to if you think this is a mistake."
)


_first_claim: list[datetime] = []


async def _first_claim_at(db: AsyncSession) -> datetime | None:
    """When the claim table got its first row. Rows are never deleted, so once read the answer
    holds for the life of the process."""
    if not _first_claim:
        first = (await db.execute(select(func.min(SignupPromoClaim.created_at)))).scalar_one_or_none()
        if first is None:
            return None
        _first_claim.append(first)
    return _first_claim[0]


async def signup_credit_state(db: AsyncSession, user_id: int) -> str | None:
    """Where the one-time signup credit of this user stands, for display only; it decides nothing.

    `granted`: the claim row of the user's inbox is theirs. `withheld`: the claim is gone without
    such a row, or the user still holds it although they already own a team, the point where it
    would have paid. `pending`: it can still pay, on the first proof of the inbox or the first
    team. None for a demo user, an unknown one, where the deployment gives no signup credit, and
    for an account without a claim row that is older than the first claim row: the claim table
    cannot say what such an account was given.
    """
    row = (await db.execute(select(
        User.email, User.email_verified_at, User.signup_promo_available, User.demo, User.created_at,
    ).where(User.id == user_id))).first()
    if row is None or row.demo:
        return None
    if not row.signup_promo_available:
        claim = (await db.execute(select(SignupPromoClaim.user_id).where(
            SignupPromoClaim.inbox == promo_inbox(row.email)))).scalar_one_or_none()
        if claim == user_id:
            return SIGNUP_CREDIT_GRANTED
        first = await _first_claim_at(db)
        if first is None or row.created_at < first:
            return None
        state = SIGNUP_CREDIT_WITHHELD
    elif row.email_verified_at is None:
        state = SIGNUP_CREDIT_PENDING
    else:
        owns = (await db.execute(
            select(Membership.id).join(Org, Org.id == Membership.org_id)
            .where(Membership.user_id == user_id, Membership.role == "owner", Org.demo.is_(False))
            .limit(1))).first()
        state = SIGNUP_CREDIT_WITHHELD if owns else SIGNUP_CREDIT_PENDING
    return state if get_settings().promo_grant_micro > 0 else None


_CAMPAIGN_CODE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
MAX_CAMPAIGN_AMOUNT_MICRO = 1_000 * 1_000_000
MAX_CAMPAIGN_TIERS = 5
_CHANGEABLE = frozenset({"amount_micro", "tiers", "cap", "ends_at", "video_allowed", "active", "note"})


class CampaignSpot(NamedTuple):
    id: int
    amount_micro: int


class CampaignError(ValueError):
    """A campaign change that cannot be made: a bad code or value, or a code already in use."""


class CampaignNotFound(LookupError):
    pass


def campaign_code(raw: str | None) -> str:
    """A code as it arrived (query string, cookie, admin call) in canonical form, or "" when it could
    never be one. Called on every read, so a junk cookie is dropped rather than queried."""
    code = (raw or "").strip().strip('"').lower()
    return code if _CAMPAIGN_CODE_RE.match(code) else ""


def spot_amount(amount_micro: int, tiers: list | None, spot: int) -> int:
    """What spot number `spot` (1 = the first signup) pays: the tier it falls in, else `amount_micro`."""
    upto = 0
    for tier in tiers or ():
        upto += int(tier["spots"])
        if spot <= upto:
            return int(tier["amount_micro"])
    return int(amount_micro)


def next_amount(campaign: PromoCampaign) -> int:
    """What the next signup through `campaign` would get."""
    return spot_amount(campaign.amount_micro, campaign.tiers, campaign.claimed + 1)


def _live(now: datetime) -> tuple:
    return (PromoCampaign.active.is_(True), PromoCampaign.claimed < PromoCampaign.cap,
            or_(PromoCampaign.ends_at.is_(None), PromoCampaign.ends_at > now))


async def open_campaign(db: AsyncSession, code: str) -> PromoCampaign | None:
    """The campaign behind `code` while it still has a spot to give, else None. Read-only: what the
    landing page shows. `take_campaign_spot` stays the only guard."""
    code = campaign_code(code)
    if not code:
        return None
    return (await db.execute(select(PromoCampaign).where(
        PromoCampaign.code == code, *_live(utcnow_naive())))).scalar_one_or_none()


async def take_campaign_spot(db: AsyncSession, code: str) -> CampaignSpot | None:
    """Stage one spot of the campaign behind `code`, or None when there is none to take. One
    conditional UPDATE, so concurrent signups never take more than `cap` spots. The caller commits
    it with the grant; a rollback gives the spot back."""
    code = campaign_code(code)
    if not code:
        return None
    now = utcnow_naive()
    row = (await db.execute(
        update(PromoCampaign).where(PromoCampaign.code == code, *_live(now))
        .values(claimed=PromoCampaign.claimed + 1, updated_at=now)
        .returning(PromoCampaign.id, PromoCampaign.amount_micro, PromoCampaign.tiers,
                   PromoCampaign.claimed))).first()
    return CampaignSpot(int(row[0]), spot_amount(row[1], row[2], int(row[3]))) if row else None


def _check_amount(amount: int) -> None:
    if not 0 < int(amount) <= MAX_CAMPAIGN_AMOUNT_MICRO:
        raise CampaignError(f"amount must be above 0 and at most {MAX_CAMPAIGN_AMOUNT_MICRO // 1_000_000} USD")


def _check(values: dict) -> None:
    amount = values.get("amount_micro")
    if amount is not None:
        _check_amount(amount)
    tiers = values.get("tiers")
    if tiers is not None:
        if not 0 < len(tiers) <= MAX_CAMPAIGN_TIERS:
            raise CampaignError(f"give 1 to {MAX_CAMPAIGN_TIERS} tiers, or clear them")
        for tier in tiers:
            if set(tier) != {"spots", "amount_micro"} or int(tier["spots"]) <= 0:
                raise CampaignError("each tier needs a positive number of spots and an amount")
            _check_amount(tier["amount_micro"])
    cap = values.get("cap")
    if cap is not None and int(cap) < 0:
        raise CampaignError("cap must not be negative")


async def create_campaign(db: AsyncSession, *, code: str, amount_micro: int, cap: int,
                          tiers: list | None = None, ends_at: datetime | None = None,
                          video_allowed: bool = False, note: str = "") -> PromoCampaign:
    """Stage a new campaign. The caller commits."""
    canonical = campaign_code(code)
    if not canonical or canonical != (code or "").strip().lower():
        raise CampaignError("code must be 1-40 lowercase letters, digits or inner hyphens")
    _check({"amount_micro": amount_micro, "cap": cap, "tiers": tiers})
    if (await db.execute(select(PromoCampaign.id).where(PromoCampaign.code == canonical))).first():
        raise CampaignError(f"campaign {canonical!r} already exists")
    campaign = PromoCampaign(code=canonical, amount_micro=int(amount_micro), tiers=tiers, cap=int(cap),
                             ends_at=ends_at, video_allowed=video_allowed, note=note)
    db.add(campaign)
    return campaign


async def change_campaign(db: AsyncSession, code: str, changes: dict) -> PromoCampaign:
    """Stage new settings on an existing campaign; `claimed` is never set by hand. The caller commits.
    A new `amount_micro`, `tiers` or `cap` applies to spots taken from now on; granted credit stays.
    Tiers count spots from the campaign's first signup, so spots already taken count toward them.
    `tiers: None` clears them."""
    unknown = set(changes) - _CHANGEABLE
    if unknown:
        raise CampaignError(f"cannot change {', '.join(sorted(unknown))}")
    _check({key: value for key, value in changes.items() if key != "tiers" or value is not None})
    campaign = (await db.execute(select(PromoCampaign).where(
        PromoCampaign.code == campaign_code(code)).with_for_update())).scalar_one_or_none()
    if campaign is None:
        raise CampaignNotFound(f"no campaign {code!r}")
    for key, value in changes.items():
        setattr(campaign, key, value)
    campaign.updated_at = utcnow_naive()
    db.add(campaign)
    return campaign
