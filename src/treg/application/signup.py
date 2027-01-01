"""Identity provisioning and first-team creation use cases."""

import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import quote, unquote

from pydantic import BaseModel
from sqlalchemy import delete, inspect as sa_inspect, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import adsconv, analytics, crypto, oauth_providers, policy, ratestore
from . import affiliates
from ..client_identity import _norm_client
from ..config import get_settings
from ..domain import money as ledger
from ..domain import referrals
from ..domain.governance import budgets, teams
from ..domain.governance.teams import make_org_membership, slugify, reserved_reason
from ..domain.identity import api_keys as managed_keys
from ..domain.identity.access import email_domain, is_blocked_email
from ..domain.identity.emails import is_machine_email, norm_email
from ..domain.identity.promotions import (
    claim_signup_promo,
    open_campaign,
    promo_inbox,
    signup_credit_state,
    signup_promo_email,
    take_campaign_spot,
)
from ..infra import dub
from ..infra.db import session_maker
from ..models import AdClickStash, EnterpriseSSO, Membership, Org, User
from ..timeutil import utcnow_naive as _utcnow_naive


def reserved_team_names() -> frozenset[str]:
    """Every catalog provider slug (a team may not read as one) and every platform slug, marked "="
    (only the whole name: platforms are ordinary words like `people` or `web`)."""
    from ..domain.catalog import store as catalog_store
    cat = catalog_store.load()
    providers = {e["provider"] for e in cat.endpoints}
    return frozenset(providers | {"=" + p for p in (getattr(cat, "platforms", {}) or {}) if p not in providers})


class SignupError(Exception):
    """A framework-neutral signup refusal translated by the HTTP router."""

    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


class MachineIdentityError(Exception):
    """A machine identity reached a human identity-provisioning command."""


class BlockedEmailError(Exception):
    """An address on a blocked email domain reached an identity door."""


class UnverifiedExistingUserError(Exception):
    """SSO cannot attach a verified assertion to an unverified existing account."""


def blocked_email(email: str, door: str) -> bool:
    """The blocklist DECISION for the identity doors, over the pure classifier `is_blocked_email`:
    True means refuse. One structured line per block, so a burst of refusals is countable from the
    logs — the refusal itself tells the caller nothing, so the log is the only detection. Fails OPEN:
    a classifier error is logged and the door stays open, because a misconfiguration must never break
    a real sign-in. `door` names the endpoint for the log only; it never reaches the caller."""
    log = logging.getLogger("treg.auth")
    try:
        if not is_blocked_email(email):
            return False
    except Exception as exc:  # noqa: BLE001 - fail open, by design
        log.error("event=blocklist_error door=%s error=%s", door, exc)
        return False
    log.warning("event=signup_blocked_domain door=%s domain=%s", door, email_domain(email))
    return True


async def find_or_create_user(
    db: AsyncSession, email: str, *, door: str = "login",
    created: set[int] | None = None, verified: bool = False, promo_eligible: bool = True,
    proven: set[int] | None = None, reject_unverified_existing: bool = False, signup_source: str = "",
) -> User:
    """Find a user by email, else register them — the user ONLY, **no auto personal org**. The shared
    core of every identity door (GitHub / Google / email OTP). A brand-new user therefore lands with
    zero teams and is asked to NAME + CREATE their first team (the dashboard's mandatory welcome, or
    `treg org create`) — we never spawn a throwaway personal org they didn't ask for. Their identity
    token is user-scoped, so it works before they have any org (org chosen per-request via X-Treg-Org).
    Only trusted email-proof callers pass verified=True; `proven` collects a user this call verified
    for the first time (see `grant_signup_promo_on_proof`). promo_eligible=False creates the user
    without a signup-credit claim and withdraws the claim of an unverified user this call proves
    for the first time, the moment that claim would pay out; a verified user is never touched. SSO
    can refuse to link an existing account that has not proved its email. `signup_source` is kept
    only on a user this call creates. Caller commits."""
    email = norm_email(email)
    # Machine identities (agents, the published demo token) are minted by an admin and act ONLY by
    # their token. This is the single choke point every identity door shares, so blocking here means
    # no door — GitHub, Google, email OTP, invite sign-in — can hand a human an agent's identity.
    # (The domains are unroutable, so a code could never be delivered anyway; this makes it explicit.)
    if is_machine_email(email):
        raise MachineIdentityError
    # Same choke point for the domain blocklist, and BEFORE the lookup on purpose: a blocked domain
    # gets no session whether or not it already has a row (sign-in, not just sign-up).
    if blocked_email(email, door):
        raise BlockedEmailError
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, signup_promo_available=promo_eligible, signup_source=signup_source)
        db.add(user)
        try:
            await db.flush()  # surfaces the unique-email violation on a concurrent first-login race
        except IntegrityError:
            await db.rollback()  # another worker just created this same new user — reuse theirs
            user = (await db.execute(select(User).where(User.email == email))).scalar_one()
            if reject_unverified_existing and user.email_verified_at is None:
                raise UnverifiedExistingUserError from None
        else:
            if created is not None:
                created.add(user.id)
    elif reject_unverified_existing and user.email_verified_at is None:
        raise UnverifiedExistingUserError
    if verified and user.email_verified_at is None:
        # Conditional, so of two proofs racing for one unverified user only the one that flips the
        # column is the first proof; the other sees no row and is an ordinary sign-in.
        first_proof = {"email_verified_at": _utcnow_naive()}
        if not promo_eligible:
            first_proof["signup_promo_available"] = False
        flipped = await db.execute(
            update(User).where(User.id == user.id, User.email_verified_at.is_(None)).values(**first_proof)
        )
        if flipped.rowcount == 1 and proven is not None:
            proven.add(user.id)
    return user


def track_signup(
    user: User, created: set[int], method: str, entry_surface: str, *, captcha: str = "",
    client: str = "browser", source: str = "",
) -> None:
    """Call only after commit. Existing users (including a concurrent signup's loser) emit nothing.
    `captcha` is the Turnstile outcome of the code request, when the deployment checks one.
    `client` is `cli` (the terminal's email door), `cli_browser` (a browser sign-in that completes a
    `treg login`), `cli_github` (`treg login --github`), `one_tap` (Google One Tap) or `browser`. `source` is the tool that
    started the signup, when it named itself (`treg login --github --source last30days`)."""
    if user.id in created:
        properties = {"signup_method": method, "entry_surface": analytics.funnel_surface(entry_surface),
                      "client": client}
        if captcha:
            properties["captcha"] = captcha
        if source:
            properties["source"] = source
        analytics.capture(user.email, "signup_completed", properties)


async def grant_signup_promo_on_proof(user_id: int) -> None:
    """Fund the team a user made before proving their inbox. Call after the proving commit.

    An unverified user (an invitation-code member, or a legacy registration) can own a team, and
    team creation is the only other claim point, so without this the first proof would leave that
    team at zero until the user made a second one. Runs only on the sign-in that first verifies the user, so a deferred
    claim is not re-asked on every sign-in. With no team yet, the claim waits for their first team.
    """
    async with session_maker() as db:
        org = (await db.execute(
            select(Org).join(Membership, Membership.org_id == Org.id)
            .where(Membership.user_id == user_id, Membership.role == "owner",
                   Org.demo.is_(False), Org.suspended.is_(False))
            .order_by(Org.created_at, Org.id).limit(1)
        )).scalar_one_or_none()
        if org is not None:
            # The team's signup conversion was queued when it was made.
            await _grant_signup_promo(db, org, user_id=user_id, conversion=False)


async def _grant_signup_promo(db: AsyncSession, org: Org, *, user_id: int, conversion: bool = True,
                              promo_code: str = "") -> int:
    """Queue team attribution and grant at most once to its verified creator.

    The user claim, money block, balance and ledger entry share one transaction. A
    failed grant rolls the claim back too; the already-created team remains usable.
    Unverified and legacy accounts get no automatic credit. Ads remain per-team and
    independent of eligibility. Demo teams never receive real funding or conversions.

    `promo_code` (the `/?promo=` link) changes only what the claim pays: a spot of a live campaign
    pays the campaign's amount as `campaign` credit in place of the gift; with no spot to take, the
    gift is paid as usual. The spot is taken in the same transaction, after the claim succeeded, so
    a refused or failed claim never uses one. Returns the campaign amount paid, else 0, so the
    first-run welcome can say what the link gave.
    """
    if org is None or org.id is None or org.demo:
        return 0
    org_id = org.id
    amount = get_settings().promo_grant_micro
    campaign_micro = 0
    try:
        pays = amount > 0 or (bool(promo_code) and await open_campaign(db, promo_code) is not None)
        claimed = pays and await _policy_grants(db, org_id, user_id) and await claim_signup_promo(db, user_id)
        try:
            if conversion:
                await adsconv.queue(db, org, adsconv.ACTION_SIGNUP)
        except Exception as exc:  # noqa: BLE001 - marketing cannot take away the signup benefit
            logging.getLogger("treg").warning("ad conversion queue failed for org %s: %s", org_id, exc)
        if claimed:
            spot = await take_campaign_spot(db, promo_code) if promo_code else None
            if spot is not None:
                await ledger.grant(db, org_id, amount_micro=spot.amount_micro, kind="campaign", once=False,
                                   campaign_id=spot.id,
                                   meta={"source": "campaign", "user_id": user_id, "campaign_id": spot.id})
                campaign_micro = spot.amount_micro
            elif amount > 0:
                await ledger.grant(db, org_id, amount_micro=amount, once=False,
                                   meta={"source": "signup", "user_id": user_id})
        await db.commit()
        return campaign_micro
    except Exception as exc:  # noqa: BLE001 - team creation already committed
        await db.rollback()
        logging.getLogger("treg").warning("promo grant failed for org %s: %s", org_id, exc)
        return 0


async def _policy_grants(db: AsyncSession, org_id: int, user_id: int) -> bool:
    """Ask the `signup_credit` decision point, only for a user who could claim right now.

    The read's transaction ends before the decision so no connection waits on the extension. A
    deferral writes nothing: the user keeps eligibility and is asked again on their next team.
    """
    email = await signup_promo_email(db, user_id)
    await db.commit()
    if email is None:
        return False
    decision = await policy.registry.signup_credit(policy.SignupCreditContext(
        user_id=user_id, org_id=org_id, email=email, canonical_inbox=promo_inbox(email),
    ))
    if decision is policy.CreditDecision.DEFER:
        logging.getLogger("treg").info("event=signup_credit_deferred org=%s user=%s", org_id, user_id)
        return False
    return True


def _ad_attribution_from(raw_cookie: str) -> tuple[str, str, str]:
    """Return (click-id field, click-id, landing), with legacy GCLID-cookie compatibility."""
    if not adsconv.enabled():
        return "", "", ""
    if not raw_cookie:
        return "", "", ""
    decoded = unquote(raw_cookie)
    parts = decoded.split("|")
    # The typed format keeps any "|" inside its landing; only the legacy format is exactly two parts.
    if len(parts) < 2 or (len(parts) > 2 and parts[0] not in ("gclid", "gbraid", "wbraid")):
        return "", "", ""
    first, separator, rest = decoded.partition("|")
    if separator and first in ("gclid", "gbraid", "wbraid"):
        click_id, _, landing = rest.partition("|")
        click_field = first
    else:
        # Old cookies were `CLICK_ID|landing` and always held a GCLID.
        click_field, click_id, landing = "gclid", first, rest
    return click_field, click_id.strip()[:255], landing.strip()[:64]


# The short install link (`architecture/ads-conversions.md`, "Capture"): a code the copied command
# carries in place of the cookie an agent's own browser never held.
AD_LINK_NS = "ad_link"
AD_LINK_TTL = timedelta(days=30)
AD_LINK_RE = re.compile(r"[a-z0-9]{6}")
AD_LINK_PER_ADDRESS = (30, 600.0)  # codes per client address per window (seconds)
_AD_LINK_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o/1/l/i: a human may retype it


async def mint_ad_link(raw_cookie: str, *, address: str) -> str | None:
    """A fresh code bound to the click in `raw_cookie`, or None when there is no usable click.
    Raises `SignupError("too_many_links")` past the per-address limit."""
    kind, click_id, landing = _ad_attribution_from(raw_cookie)
    if not click_id:
        return None
    code = "".join(secrets.choice(_AD_LINK_ALPHABET) for _ in range(6))
    per_address, window_s = AD_LINK_PER_ADDRESS
    async with session_maker() as db:
        if not await ratestore.rate_check(db, "ad_link_ip", ratestore.ip_limit(address, per_address), window_s):
            await db.rollback()
            raise SignupError("too_many_links")
        await ratestore.sweep(db, AD_LINK_NS)
        await ratestore.kv_put(db, AD_LINK_NS, crypto.hash_token(code),
                               {"cookie": quote(f"{kind}|{click_id}|{landing}", safe=""),
                                "minted_at": time.time()},
                               ttl_s=AD_LINK_TTL.total_seconds())
        await db.commit()
    return code


async def redeem_ad_link(code: str) -> tuple[str, int]:
    """(cookie value, seconds it may still live) for a code, or ("", 0) for an unknown, expired,
    already redeemed or malformed code. A code redeems once."""
    if not code or not AD_LINK_RE.fullmatch(code) or not adsconv.enabled():
        return "", 0
    async with session_maker() as db:
        row = await ratestore.kv_take(db, AD_LINK_NS, crypto.hash_token(code))
        await db.commit()
    cookie = str((row or {}).get("cookie") or "")
    max_age = int(float((row or {}).get("minted_at") or 0) + AD_CLICK_STASH_TTL.total_seconds() - time.time())
    if not cookie or max_age <= 0:
        return "", 0
    return cookie, max_age


async def stash_ad_click(email: str, raw_cookie: str) -> None:
    """Remember an observed click for this email; never log this first-party association."""
    try:
        kind, click_id, landing = _ad_attribution_from(raw_cookie)
        if not click_id:
            return
        async with session_maker() as db:
            if db.bind.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            now = _utcnow_naive()
            stmt = insert(AdClickStash).values(
                email=email.strip().lower(), raw_cookie=quote(f"{kind}|{click_id}|{landing}", safe=""),
                created_at=now, updated_at=now,
            )
            await db.execute(stmt.on_conflict_do_update(
                index_elements=["email"],
                set_={"raw_cookie": stmt.excluded.raw_cookie, "updated_at": now},
                where=AdClickStash.updated_at <= now,
            ))
            await db.commit()
    except Exception:  # noqa: BLE001 - the ad click stash is optional; sign-in continues
        # Exception text can contain SQL parameters (email and click id), so omit it too.
        logging.getLogger("treg").warning("ad click stash failed; sign-in continues")


# Google accepts a click conversion for 90 days, and the `treg_ad` cookie lives as long.
AD_CLICK_STASH_TTL = timedelta(days=90)


async def _ad_cookie_for(db: AsyncSession, email: str, raw_cookie: str) -> str:
    if raw_cookie or not adsconv.enabled():
        return raw_cookie
    stash = await db.get(AdClickStash, email.strip().lower())
    if stash is not None and stash.updated_at >= _utcnow_naive() - AD_CLICK_STASH_TTL:
        return stash.raw_cookie
    return ""


async def _forget_ad_click(db: AsyncSession, email: str) -> None:
    """The team now holds the click itself, so the email association has no further use."""
    await db.execute(delete(AdClickStash).where(AdClickStash.email == email.strip().lower()))


async def purge_expired_ad_clicks(*, session_factory=session_maker) -> dict:
    """Delete stash rows past the lookup window; run daily by `treg-worker admin purge-ad-clicks`."""
    async with session_factory() as db:
        result = await db.execute(
            delete(AdClickStash).where(AdClickStash.updated_at < _utcnow_naive() - AD_CLICK_STASH_TTL))
        await db.commit()
    return {"deleted": result.rowcount or 0}


_UTM_FIELDS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_referrer")


def _utm_attribution_from(raw_cookie: str) -> dict[str, str]:
    """First-touch traffic source from the `treg_utm` cookie (set by web/sitetrack.js):
    `source|medium|campaign|term|content|referring-host`, URL-encoded. Missing/short cookies yield
    fewer fields; anything unparseable yields nothing. Values are capped so a hostile cookie cannot
    bloat the row."""
    if not raw_cookie:
        return {}
    parts = [part.strip()[:100] for part in unquote(raw_cookie).split("|")]
    return {key: value for key, value in zip(_UTM_FIELDS, parts) if value}


def _default_managed_auth(org: Org) -> None:
    """A new team starts with Managed Auth on for the default providers
    (`end_user_default_providers`); an admin can still turn it, or each provider, off."""
    defaults = [p for p in get_settings().end_user_default_list
                if (provider := oauth_providers.get(p)) is not None and provider.auth_kind == "oauth"]
    org.end_users_enabled = bool(defaults)
    org.end_user_providers = defaults or None


def _stamp_utm(org: Org, raw_cookie: str) -> None:
    """Persist the first-touch source on a brand-new team. Independent of the Google-Ads `treg_ad`
    path: a sponsor link or a newsletter has no click id, and this is what lets us count its
    signups. Called at team creation, like `_ad_attribution_from`."""
    for key, value in _utm_attribution_from(raw_cookie).items():
        setattr(org, key, value)


async def _redeem_referral(
    db: AsyncSession, raw_cookie: str, user: User, org: Org,
) -> None:
    """Attribute a brand-new team to whoever's link brought them here. Owes nothing yet; the bonus
    is earned at the team's first paid top-up, not at signup (see referrals.py).

    Team creation is the right and only redemption point: `find_or_create_user` deliberately makes
    no org, so this is where a person first becomes a tenant with a balance. It fires on every team
    a user creates, and `referrals.attribute` refuses self-referrals, demo teams, unknown codes, and
    orgs that already carry a referral.

    A referral is a marketing nicety and a signup is not. Nothing here may ever be the reason
    someone cannot make a team.
    """
    org_id = None
    try:
        # A failed promo grant just before this rolled the session back, which expired every object
        # it tracks; revive both before their first attribute read becomes implicit async I/O
        # (MissingGreenlet). No-ops on the happy path.
        for obj in (user, org):
            if sa_inspect(obj).expired:
                await db.refresh(obj)
        org_id = org.id
        code = referrals.normalize_code((raw_cookie or "").strip('"'))
        if code:
            await referrals.attribute(db, user=user, org=org, code=code)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("treg").warning("referral attribution failed for org %s: %s", org_id, exc)


async def _partner_code(db: AsyncSession, code: str) -> str:
    """A typed code as a Dub partner's link key, or "" when Dub is off, the code is malformed, or it
    is a treg friend-referral code. A friend referral comes only from the `?ref=` link, never from
    a typed code."""
    code = dub.valid_partner_code(code)
    if not code or not affiliates.enabled():
        return ""
    if await referrals.user_by_code(db, code):
        logging.getLogger("treg").info("typed code is a friend-referral code; ignored")
        return ""
    return code


async def create_org(
    *, user: User, name: str, ad_cookie: str, utm_cookie: str, referral_cookie: str,
    first_team_only: bool = False,
    affiliate_cookie: str = "", ref_code: str = "", client_country: str = "", promo_cookie: str = "",
) -> dict:
    """`ref_code` is a Dub partner's code typed at a CLI or agent signup; a Dub link click
    (`affiliate_cookie`) wins over it. The friend referral comes only from `referral_cookie`.
    `promo_cookie` is the promo campaign code from a `/?promo=` link."""
    async with session_maker() as db:
        # Previously registered identities may still hold tokens, so check this door too.
        if blocked_email(user.email, "create_org"):
            raise SignupError("blocked_domain")
        if not user.is_superadmin and reserved_reason(name, reserved_team_names()):
            raise SignupError("reserved_name")
        click_field, gclid, landing = _ad_attribution_from(
            await _ad_cookie_for(db, user.email, ad_cookie))
        partner_code = await _partner_code(db, ref_code)
        if await affiliates.brought_before(db, user) or await affiliates.existing_customer(db, user):
            affiliate_cookie = partner_code = ""
        # The slug is chosen before the user lock, so a concurrent create can claim it before this
        # insert flushes or commits; either fails on the unique index and retries a fresh lookup.
        for _ in range(3):
            try:
                org, token = await make_org_membership(
                    db, user, name=name, slug_base=slugify(name), role="owner", first_team_only=first_team_only,
                )
                _default_managed_auth(org)
                if gclid:
                    org.ad_gclid = gclid
                    org.ad_click_id_type = click_field
                    org.ad_landing = landing or None
                    # asyncpg rejects aware datetimes for this TIMESTAMP WITHOUT TIME ZONE column.
                    org.ad_click_at = _utcnow_naive()
                    db.add(org)
                    await _forget_ad_click(db, user.email)  # inside the loop: a rollback undoes it
                _stamp_utm(org, utm_cookie)
                db.add(org)
                affiliate = affiliates.stage_lead(db, org=org, user=user, click_id=affiliate_cookie,
                                                  partner_code=partner_code, country=client_country)
                await db.commit()
                break
            except IntegrityError:
                await db.rollback()
        else:
            raise SignupError("slug_conflict")
        # Read the response now: a failed promo grant below rolls the session back, which expires
        # every tracked object, and a lazy reload after that is implicit async I/O (MissingGreenlet).
        response = {
            "org": org.slug,
            "org_id": org.id,
            "name": org.name,
            "role": "owner",
            "token": token,
        }
        if campaign_micro := await _grant_signup_promo(db, org, user_id=user.id, promo_code=promo_cookie):
            response["campaign_credit_micro"] = campaign_micro
        if signup_credit := await signup_credit_state(db, user.id):
            response["signup_credit"] = signup_credit
        if not affiliate:
            await _redeem_referral(db, referral_cookie, user, org)
        return response


class AgentIn(BaseModel):
    name: str
    role: str = "member"
    daily_call_cap: int = -1
    daily_spend_cap_micro: int | None = None
    tool_access: list[str] | None = None
    project_access: list | None = None
    local_run_enabled: bool = True
    promoted_member: str | None = None
    promoted_client: str | None = None
    pinned_tags: dict | None = None


@dataclass(frozen=True)
class IssuedAgentKey:
    org: Org
    user: User
    membership: Membership
    token: str
    key_id: int


async def issue_agent_key(
    db: AsyncSession, org_id: int, shown: str, body: AgentIn, *, actor_email: str,
    normalize_tool_access: Callable[[list[str] | None, list[str] | None], list[str] | None],
) -> IssuedAgentKey:
    org = await db.get(Org, org_id, populate_existing=True)
    if org is None:
        raise teams.AgentConflict("team no longer exists")
    try:
        user, membership, is_new = await teams.agent_membership(db, org, shown, created_by=actor_email)
        sent = body.model_fields_set

        def _keep(field: str, current):
            return getattr(body, field) if is_new or field in sent else current

        membership.role = _keep("role", membership.role)
        membership.daily_call_cap = _keep("daily_call_cap", membership.daily_call_cap)
        membership.daily_spend_cap_micro = _keep("daily_spend_cap_micro", membership.daily_spend_cap_micro)
        if is_new or "tool_access" in sent:
            membership.tool_access = normalize_tool_access(body.tool_access, membership.tool_access)
        membership.project_access = _keep("project_access", membership.project_access)
        membership.local_run_enabled = _keep("local_run_enabled", membership.local_run_enabled)
        if is_new or "promoted_member" in sent or "promoted_client" in sent:
            member = norm_email(body.promoted_member or "")
            client = _norm_client(body.promoted_client or "")
            membership.promoted_from = f"{member}|{client}" if member and client else ""
        pins = _keep("pinned_tags", membership.pinned_tags)
        if pins:
            if len(pins) > budgets.META_MAX_KEYS:
                raise budgets.BudgetPolicyError(422, f"a token may be pinned to at most {budgets.META_MAX_KEYS} tags")
            pins = dict(budgets.validate_tag_pair(k, v) for k, v in pins.items())
        membership.pinned_tags = pins or None
        enterprise = await db.get(EnterpriseSSO, org_id)
        token, key = await managed_keys.rotate_agent_key(
            db, membership, user, actor_email=actor_email,
            sso_org_id=org_id if enterprise is not None and enterprise.enforced else None,
        )
        await db.commit()
    except budgets.BudgetPolicyError:
        await db.rollback()
        raise
    except managed_keys.RotationConflict as exc:
        await db.rollback()
        raise teams.AgentConflict("another rotation already replaced this agent key") from exc
    except IntegrityError as exc:
        await db.rollback()
        raise teams.AgentConflict("another request already created or rotated this agent") from exc
    return IssuedAgentKey(org, user, membership, token, key.id)
