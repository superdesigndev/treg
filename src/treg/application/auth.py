"""Authentication use cases and their transaction boundaries."""

from __future__ import annotations

import logging
import json

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import re
import secrets as _secrets
import time
from typing import Any, NamedTuple
from urllib.parse import quote

from cryptography.fernet import InvalidToken
from sqlalchemy import delete, func, tuple_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import audit, crypto, email as email_sender, ratestore
from ..application.onboard import demo as demo_seed
from ..application.onboard import first_run
from ..infra import db as database
from ..infra import google_id_token, turnstile
from ..config import get_settings
from ..domain.identity import session as sess
from ..domain.identity import mcp_oauth
from ..domain.identity import api_keys as managed_keys
from ..domain.identity.access import (
    TeamSSORequired,
    lock_user,
    read_credential,
    resolve_org,
    sso_team_allowed,
    user_from_session,
)
from ..domain.identity.emails import is_machine_email, is_plain_address, norm_email
from ..domain.identity.promotions import signup_credit_state
from ..domain.identity.mcp_oauth import (
    ensure_grant,
    issue_refresh,
    refresh_is_live,
    revoke_refresh_family,
)
from ..models import ApiKey, Ephemeral, Invite, Membership, OAuthClient, OAuthCode, OAuthGrant, OAuthRefresh, Org, Tool, User
from ..timeutil import as_naive as _as_naive
from ..timeutil import utcnow_naive as _utcnow_naive
from . import signup


EMAIL_CODE_TTL = 10 * 60  # seconds a code stays valid
MAX_OTP_ATTEMPTS = 5  # invalidate a code after this many wrong guesses (brute-force guard)
OTP_NS = "otp"
OTP_START_NS = "otp_start"
OTP_UNUSED_NS = "otp_unused"  # a code was sent and no sign-in followed: the next one is a retry
OTP_UNUSED_TTL = 24 * 3600  # people whose code never arrived often come back hours later
OTP_START_WINDOW_S = 900      # 15 minutes
OTP_START_MAX_PER_EMAIL = 5   # code requests for one inbox per window (caps bombing a single victim)
OTP_START_MAX_PER_IP = 30     # code requests from one IP per window (looser — offices/NAT share an IP)
TURNSTILE_ACTION = "email_start"  # must match the action the sign-in forms pass to captcha.js
SOCIAL_TURNSTILE_ACTION = "social_start"  # must match the action the social check page passes
SOCIAL_CHECK_NS = "social_check"
SOCIAL_CHECK_RATE_NS = "social_check_rate"
SOCIAL_CHECK_MAX_PER_IP = 30  # siteverify calls from one IP per window; past it the token is ignored
AUTH_CODE_TTL_S = 300   # a code is redeemed within seconds; five minutes is generous, not a window


# Shared auth state, including the social-login return path, lives in the existing Ephemeral table.
# Keys hash the poll/state capabilities; codes and result credentials are encrypted at rest.
CLI_LOGIN_NS = "cli_login"
CLI_OAUTH_NS = "cli_oauth"
SETUP_CODE_NS = "setup_code"
SETUP_CODE_RATE_NS = "setup_code_rate"
SETUP_CODE_TTL_S = 900
SETUP_CODE_RATE_WINDOW_S = 900
SETUP_CODE_MAX_PER_USER = 30
SETUP_CODE_MAX_TRIES_PER_IP = 60
CLI_GC_BATCH_SIZE = 100
HANDSHAKE_TTL = 600                  # seconds an abandoned login handshake lingers before eviction
CLI_APPROVE_MAX_TRIES = 8           # wrong pairing-code attempts before a pending login is discarded
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # unambiguous (no O/0/I/1); matches the CLI's charset
SETUP_CODE_PREFIX = "tsc_"
_SETUP_CODE_ALPHABET = _PAIR_ALPHABET.lower()
_SETUP_CODE_RE = re.compile(rf"{SETUP_CODE_PREFIX}[{_SETUP_CODE_ALPHABET}]{{20}}")


async def _prune_handshakes() -> None:
    """Remove one bounded batch on CLI start, in a separate transaction."""
    async with _cli_store_session() as db:
        expired = (select(Ephemeral.ns, Ephemeral.k).where(
            Ephemeral.ns.in_((CLI_LOGIN_NS, CLI_OAUTH_NS, GITHUB_DEVICE_NS, SETUP_CODE_NS)),
            Ephemeral.expires_at <= _utcnow_naive(),
        ).order_by(Ephemeral.expires_at).limit(CLI_GC_BATCH_SIZE)
                   .with_for_update(skip_locked=True).cte("expired_cli_handshakes")
                   .prefix_with("MATERIALIZED", dialect="postgresql"))
        # Fix the candidate set once: a nested-loop DELETE may otherwise re-evaluate a limited
        # SKIP LOCKED subquery after each deletion and exceed the batch size.
        await db.execute(delete(Ephemeral).where(
            tuple_(Ephemeral.ns, Ephemeral.k).in_(select(expired.c.ns, expired.c.k)),
            Ephemeral.expires_at <= _utcnow_naive(),
        ).execution_options(synchronize_session=False))
        await db.commit()


class EmailAuthError(Exception):
    """A framework-neutral email-auth refusal translated by the HTTP router."""

    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


class CliPairingError(Exception):
    """A framework-neutral CLI pairing refusal translated by the HTTP router."""

    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


@asynccontextmanager
async def _cli_store_session() -> AsyncIterator[AsyncSession]:
    """Fail closed without logging SQL parameters, credentials or connection details.

    Cancellation propagates and the session rolls back. A lost commit acknowledgement may have
    consumed a result; never republish it or fall back to a process-local copy.
    """
    try:
        async with database.session_maker() as db:
            yield db
    except (SQLAlchemyError, OSError, InvalidToken):
        raise CliPairingError("unavailable") from None


class SocialLoginError(Exception):
    """A framework-neutral social-login outcome translated by the HTTP router."""

    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


class IdentityLookupError(Exception):
    """The presented browser or token identity did not resolve to an active user."""


class InviteSigninError(Exception):
    """A framework-neutral invite sign-in refusal translated by the HTTP router."""

    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


class OAuthServerError(Exception):
    """A framework-neutral OAuth refusal translated by the HTTP router."""

    def __init__(
        self, error: str, description: str, *, status: int = 400, redirect: bool = False,
    ):
        self.error = error
        self.description = description
        self.status = status
        self.redirect = redirect
        super().__init__(error)


class OAuthGrantError(Exception):
    """A framework-neutral grant-management refusal translated by the HTTP router."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True)
class VerifiedEmail:
    token: str
    email: str
    session_cookie: str


@dataclass(frozen=True)
class SocialLoginStart:
    state: str
    url: str


@dataclass(frozen=True)
class SocialLoginProof:
    user: User
    cli_state: tuple | None


@dataclass(frozen=True)
class SocialCheckPending:
    """A provider proved an address with no verified user yet; the browser check decides its credit."""
    nonce: str


@dataclass(frozen=True)
class RevokedIdentityTokens:
    token: str
    email: str
    session_cookie: str


@dataclass(frozen=True)
class CurrentIdentity:
    email: str
    onboarded: bool
    github: bool
    org_id: int | None = None
    org: str | None = None
    role: str | None = None
    avatar_key: str | None = None
    review_offers: bool = True
    user_id: int | None = None
    is_person: bool = False


@dataclass(frozen=True)
class InviteCodePrefill:
    email: str


@dataclass(frozen=True)
class OAuthAuthorizationView:
    client_id: str
    client_name: str
    client_uri: str
    client_kind: str
    user_email: str
    teams: list[dict]
    scope: str = ""
    new_team: str = ""   # a new account: the first team approving makes, by its likely name


async def _check_browser(
    captcha_token: str, client_ip: str, client: str = "browser", *,
    action: str = TURNSTILE_ACTION, refuse: bool = True,
) -> tuple[str, bool]:
    """Classify the Turnstile token and decide (outcome, promo_eligible) for this request.

    Off: no outcome, nothing changes. `observe` only records. `enforce` refuses a missing or
    invalid token, and lets an unanswered check through without signup credit, so a Cloudflare
    outage costs a new account its credit rather than costing everyone their sign-in. A browser
    that could not get a token says why (`turnstile.client_reason`), which only picks the message.
    With `refuse=False` (a provider already proved the identity) nothing is refused; any outcome
    but `pass` only withholds credit.
    """
    if not turnstile.enabled():
        return "", True
    outcome = await turnstile.verify(captcha_token, action=action, remote_ip=client_ip)
    reason = turnstile.client_reason(captcha_token)
    mode = get_settings().turnstile_mode
    logging.getLogger("treg").info(
        "event=turnstile_%s outcome=%s reason=%s client=%s mode=%s",
        action, outcome, reason or "-", client, mode)
    if mode != "enforce":
        return outcome, True
    if not refuse:
        return outcome, outcome == turnstile.PASS
    if outcome == turnstile.MISSING and reason in ("blocked", "pending"):
        raise EmailAuthError(f"captcha_{reason}")
    if outcome in (turnstile.MISSING, turnstile.INVALID):
        raise EmailAuthError("captcha_failed")
    return outcome, outcome == turnstile.PASS


async def start_email_login(
    email: str, client_ip: str, *, captcha_token: str = "", client: str = "browser",
) -> dict:
    """Issue and deliver an email OTP, committing its rate and one-time state atomically."""
    email = norm_email(email)
    if not is_plain_address(email):
        raise EmailAuthError("invalid_email")
    if email.endswith("@" + demo_seed.DEMO_DOMAIN):
        raise EmailAuthError("demo_address")
    if is_machine_email(email):
        raise EmailAuthError("machine_identity")
    if signup.blocked_email(email, "otp_start"):  # refuse early: no code, no mail, no rate window
        raise EmailAuthError("blocked_domain")

    # The rate window comes first and counts refused requests too, so junk tokens cannot drive
    # unbounded siteverify calls; it commits before the check so no connection waits on Cloudflare.
    async with database.session_maker() as db:
        await ratestore.sweep(db, OTP_START_NS)
        allowed = await ratestore.rate_check(
            db, OTP_START_NS,
            [(f"e:{email}", OTP_START_MAX_PER_EMAIL),
             *ratestore.ip_limit(client_ip, OTP_START_MAX_PER_IP, key=f"i:{client_ip}")],
            OTP_START_WINDOW_S,
        )
        await db.commit()
    if not allowed:
        raise EmailAuthError("rate_limited")
    # A designated account has no inbox: its configured code hash is issued instead, so the
    # verify path, attempt count and TTL are exactly those of an emailed code. Nothing is mailed
    # and its credit was settled long ago, so it skips the browser check (reviewers may script it).
    fixed_hash = get_settings().fixed_login_code_hashes.get(email)
    captcha, promo_eligible = ("", True) if fixed_hash else await _check_browser(captcha_token, client_ip, client)

    async with database.session_maker() as db:
        code = f"{_secrets.randbelow(1_000_000):06d}"
        await ratestore.kv_put(
            db, OTP_NS, email,
            {"hash": fixed_hash or crypto.hash_token(code), "attempts": MAX_OTP_ATTEMPTS,
             "captcha": captcha, "promo": promo_eligible},
            EMAIL_CODE_TTL,
        )
        await ratestore.sweep(db, OTP_UNUSED_NS)
        retry = not await ratestore.kv_claim(db, OTP_UNUSED_NS, email, OTP_UNUSED_TTL)
        await db.commit()

    result = {"sent": True, "email": email}
    if fixed_hash:
        return result
    if get_settings().expose_dev_code:
        print(f"[email-otp] {email} -> {code}")
        result["dev_code"] = code
    else:
        await email_sender.send_otp(email, code, ttl_minutes=EMAIL_CODE_TTL // 60, retry=retry)
    return result


async def verify_email_login(
    email: str, code: str, *, entry_surface: str = "", client: str = "browser",
) -> VerifiedEmail:
    """Consume an email OTP and return both CLI and browser credentials for the proven identity."""
    email = norm_email(email)
    async with database.session_maker() as db:
        # Like approve_cli_login: UPDATE serializes on PostgreSQL and SQLite (where FOR UPDATE is
        # ignored). Keep the lock through the compare and the attempt decrement.
        row = (await db.execute(update(Ephemeral).where(
            Ephemeral.ns == OTP_NS, Ephemeral.k == email,
        ).values(k=Ephemeral.k).returning(Ephemeral)
          .execution_options(synchronize_session=False))).scalar_one_or_none()
        if row is None or row.expires_at < _utcnow_naive():
            if row is not None:
                await db.delete(row)
            await db.commit()
            raise EmailAuthError("invalid_code")
        entry = row.v
        if not hmac.compare_digest(entry["hash"], crypto.hash_token(code.strip())):
            if entry["attempts"] <= 1:
                await db.delete(row)
            else:
                row.v = {**entry, "attempts": entry["attempts"] - 1}
            await db.commit()
            raise EmailAuthError("invalid_code")
        await db.delete(row)
        await ratestore.kv_pop(db, OTP_UNUSED_NS, email)
        created: set[int] = set()
        proven: set[int] = set()
        try:
            user = await signup.find_or_create_user(
                db, email, door="otp_verify", created=created, verified=True,
                promo_eligible=entry.get("promo", True), proven=proven)
        except signup.MachineIdentityError as exc:
            raise EmailAuthError("machine_identity") from exc
        except signup.BlockedEmailError as exc:  # a code minted before the domain was listed
            raise EmailAuthError("blocked_domain") from exc
        if user.suspended:
            raise EmailAuthError("suspended")
        await db.commit()
        if proven:
            await signup.grant_signup_promo_on_proof(user.id)
        if entry.get("captcha"):
            # Paired with event=turnstile_email_start: per outcome, how many code requests were
            # redeemed, i.e. how many people enforce would have refused. Existing users included.
            logging.getLogger("treg").info(
                "event=turnstile_email_verify outcome=%s new_user=%s client=%s",
                entry["captcha"], user.id in created, client)
        signup.track_signup(user, created, "email", entry_surface, captcha=entry.get("captcha", ""),
                            client=client)
        token = sess.make_identity(
            user.id, user.token_version, ttl=sess.BOOTSTRAP_TTL_SECONDS,
            scope=sess.BOOTSTRAP_SCOPE,
        )
        session_cookie = sess.make_session(user.id, token_version=user.token_version)
        return VerifiedEmail(token=token, email=user.email, session_cookie=session_cookie)


def _norm_pair_code(code: str | None) -> str:
    """Normalise a login pairing code for comparison: strip, uppercase, drop separators/whitespace so
    `7f3k`, `7F3K`, ` 7F3K ` all match. Empty stays empty (an empty code never matches)."""
    return "".join((code or "").split()).replace("-", "").upper()


async def start_cli_login() -> dict:
    """Mint and retain the server side of a CLI pairing handshake."""
    login_id = _secrets.token_urlsafe(18)
    code = "".join(_secrets.choice(_PAIR_ALPHABET) for _ in range(4))
    await _prune_handshakes()
    async with _cli_store_session() as db:
        db.add(Ephemeral(
            ns=CLI_LOGIN_NS, k=crypto.hash_token(login_id),
            v={"code": crypto.encrypt(code), "attempts": CLI_APPROVE_MAX_TRIES},
            expires_at=_utcnow_naive() + timedelta(seconds=HANDSHAKE_TTL),
        ))
        await db.commit()
    return {"login_id": login_id, "code": code}


async def poll_cli_login(login_id: str) -> dict:
    """Return a completed handshake exactly once, otherwise report it pending."""
    async with _cli_store_session() as db:
        key = crypto.hash_token(login_id)
        pending = await db.get(Ephemeral, (CLI_LOGIN_NS, key))
        if pending is None or (pending.expires_at > _utcnow_naive() and "result" not in pending.v):
            return {"status": "pending"}  # no writes or commit for the ordinary waiting poll
        # DELETE RETURNING arbitrates competing consumers in the database. A pending entry must
        # survive polling, and no credential leaves this function before deletion is committed.
        entry = (await db.execute(delete(Ephemeral).where(
            Ephemeral.ns == CLI_LOGIN_NS, Ephemeral.k == key,
            (Ephemeral.v["result"].as_string().is_not(None))
            | (Ephemeral.expires_at <= _utcnow_naive()),
        ).returning(Ephemeral.v, Ephemeral.expires_at)
          .execution_options(synchronize_session=False))).one_or_none()
        result = {"status": "pending"}
        if entry is not None and entry.expires_at > _utcnow_naive() and "result" in entry.v:
            result = json.loads(crypto.decrypt(entry.v["result"]))
        await db.commit()
        return result


async def _orgs_brief(user: User, db: AsyncSession, sso_org_id: int | None = None) -> list[dict]:
    """The /login picker prefers active teams, then real teams over personal ones, then most tools.
    `personal` mirrors the dashboard's rule: the auto-created org named after the user's email."""
    memberships = (await db.execute(
        select(Membership).where(Membership.user_id == user.id))).scalars().all()
    org_ids = [m.org_id for m in memberships]
    if not org_ids:
        return []
    orgs = {o.id: o for o in (await db.execute(
        select(Org).where(Org.id.in_(org_ids)))).scalars().all()}
    counts = dict((await db.execute(
        select(Tool.org_id, func.count(Tool.id)).where(Tool.org_id.in_(org_ids)).group_by(Tool.org_id))).all())
    out = []
    for m in memberships:
        o = orgs.get(m.org_id)
        if o is None or not await sso_team_allowed(db, m, sso_org_id):
            continue
        out.append({"slug": o.slug, "name": o.name, "role": m.role, "suspended": bool(o.suspended),
                    "tool_count": counts.get(o.id, 0), "personal": o.name == user.email})
    out.sort(key=lambda r: (r["suspended"], r["personal"], -r["tool_count"], r["name"].lower()))
    return out


async def cli_orgs(session_cookie: str) -> dict:
    async with database.session_maker() as db:
        user = await user_from_session(session_cookie, db)
        if user is None:
            return {"email": None, "orgs": []}
        sso_org_id = (sess.read_session_claims(session_cookie) or {}).get("sso_org_id")
        orgs = await _orgs_brief(user, db, sso_org_id)
        return {"email": user.email, "orgs": orgs}


async def _team_default_key(
    db: AsyncSession, user: User, org: Org | None, sso_org_id: int | None,
) -> ApiKey | None:
    """The person's usable Default key for a team, or the refusal that applies."""
    membership = (await db.execute(select(Membership).where(
        Membership.user_id == user.id, Membership.org_id == org.id,
    ))).scalar_one_or_none() if org else None
    if membership is None or (sso_org_id is not None and sso_org_id != org.id):
        raise CliPairingError("not_member")
    if not await sso_team_allowed(db, membership, sso_org_id):
        raise CliPairingError("sign_in_through_sso")
    if org.suspended:
        raise CliPairingError("org_suspended")
    default = await managed_keys.ensure_default_key(db, membership, user)
    if default is not None and default.state != managed_keys.ACTIVE:
        raise CliPairingError("default_key_disabled")
    return default


async def approve_cli_login(
    session_cookie: str, login_id: str, code: str | None, requested_org: str | None,
) -> dict:
    async with _cli_store_session() as db:
        user = await user_from_session(session_cookie, db)
        if user is None:
            raise CliPairingError("no_session")
        sso_org_id = (sess.read_session_claims(session_cookie) or {}).get("sso_org_id")
        if sso_org_id is not None:
            requested = await resolve_org(requested_org or "", db)
            if requested is None or requested.id != sso_org_id:
                raise CliPairingError("not_member")
        # The pairing code proves the approver is the same person who ran `treg login` (the code is
        # shown only in that terminal). Validate it after session resolution and before org lookup so
        # a phished login link cannot complete and the poll endpoint stays codeless.
        # Like identity.lock_user: UPDATE serializes on PostgreSQL and SQLite (where FOR UPDATE
        # is ignored). Keep the lock through attempts, org/key lookup and result publication.
        pending = (await db.execute(update(Ephemeral).where(
            Ephemeral.ns == CLI_LOGIN_NS, Ephemeral.k == crypto.hash_token(login_id),
        ).values(k=Ephemeral.k).returning(Ephemeral)
          .execution_options(synchronize_session=False))).scalar_one_or_none()
        if pending is None or pending.expires_at <= _utcnow_naive() or "code" not in pending.v:
            raise CliPairingError("expired")
        expected = crypto.decrypt(pending.v["code"])
        tries_left = pending.v["attempts"]
        typed = _norm_pair_code(code)
        if not typed or not hmac.compare_digest(expected.encode(), typed.encode()):
            if tries_left <= 1:  # discard first when the final permitted miss is consumed
                await db.delete(pending)
            else:
                pending.v = {**pending.v, "attempts": tries_left - 1}
            await db.commit()  # the refusal must retain the globally consumed attempt
            raise CliPairingError("too_many_wrong_codes" if tries_left <= 1 else "wrong_code")
        active_org: str | None = None
        default = None
        if requested_org:
            org = await resolve_org(requested_org, db)
            default = await _team_default_key(db, user, org, sso_org_id)
            active_org = org.slug
        result = {"token": sess.make_identity(
            user.id, user.token_version, org=active_org,
            ttl=None if active_org else sess.BOOTSTRAP_TTL_SECONDS,
            key_generation=default.default_generation if default else None,
            scope=sess.TEAM_SCOPE if active_org else sess.BOOTSTRAP_SCOPE,
            sso_org_id=sso_org_id,
        ), "email": user.email}
        if active_org:
            result["active_org"] = active_org
        # An org/key lookup can outlast the handshake. Refuse without consuming or publishing it;
        # rolling back also undoes any Default-key creation in this transaction.
        if pending.expires_at <= _utcnow_naive():
            raise CliPairingError("expired")
        pending.v = {"result": crypto.encrypt(json.dumps(result))}
        pending.expires_at = _utcnow_naive() + timedelta(seconds=HANDSHAKE_TTL)
        await db.commit()
        return {"ok": True, "email": user.email, "active_org": active_org}


async def _setup_code_allowed(key: list[tuple[str, int]]) -> None:
    async with _cli_store_session() as db:
        await ratestore.sweep(db, SETUP_CODE_RATE_NS)
        allowed = await ratestore.rate_check(
            db, SETUP_CODE_RATE_NS, key, SETUP_CODE_RATE_WINDOW_S, atomic=True)
        await db.commit()
    if not allowed:
        raise CliPairingError("rate_limited")


async def issue_setup_code(session_cookie: str, org_ref: str) -> dict:
    """Mint a one-time code that signs a CLI in as this person, in this team."""
    claims = sess.read_session_claims(session_cookie)
    if claims is None:
        raise CliPairingError("no_session")
    await _setup_code_allowed([(f"u:{claims['uid']}", SETUP_CODE_MAX_PER_USER)])
    await _prune_handshakes()
    sso_org_id = claims.get("sso_org_id")
    code = SETUP_CODE_PREFIX + "".join(_secrets.choice(_SETUP_CODE_ALPHABET) for _ in range(20))
    async with _cli_store_session() as db:
        await lock_user(db, claims["uid"])
        user = await user_from_session(session_cookie, db)
        if user is None:
            raise CliPairingError("no_session")
        org = await resolve_org(org_ref, db)
        default = await _team_default_key(db, user, org, sso_org_id)
        if default is None:
            raise CliPairingError("not_member")
        db.add(Ephemeral(
            ns=SETUP_CODE_NS, k=crypto.hash_token(code),
            v={"uid": user.id, "tv": user.token_version, "org_id": org.id,
               "kg": default.default_generation, "sso_org_id": sso_org_id},
            expires_at=_utcnow_naive() + timedelta(seconds=SETUP_CODE_TTL_S),
        ))
        await db.commit()
        return {"code": code, "org": org.slug, "expires_in": SETUP_CODE_TTL_S}


async def exchange_setup_code(code: str, client_ip: str, signed_in_as: str = "") -> dict:
    """Trade a live setup code for its team's Default key, once. Every refusal rolls the
    transaction back, so it leaves the code usable."""
    await _setup_code_allowed(
        ratestore.ip_limit(client_ip, SETUP_CODE_MAX_TRIES_PER_IP, key=f"i:{client_ip}"))
    code = code.strip().lower()
    if not _SETUP_CODE_RE.fullmatch(code):
        raise CliPairingError("invalid_setup_code")
    async with _cli_store_session() as db:
        issued = await ratestore.kv_take(db, SETUP_CODE_NS, crypto.hash_token(code))
        if issued is None:
            raise CliPairingError("invalid_setup_code")
        await lock_user(db, issued["uid"])
        user = await db.get(User, issued["uid"])
        if user is None or user.suspended or user.token_version != issued["tv"]:
            raise CliPairingError("invalid_setup_code")
        org = await db.get(Org, issued["org_id"])
        default = await _team_default_key(db, user, org, issued["sso_org_id"])
        if default is None or default.default_generation != issued["kg"]:
            raise CliPairingError("invalid_setup_code")
        if signed_in_as and norm_email(signed_in_as) != norm_email(user.email):
            raise CliPairingError("other_account")
        managed_keys.audit_event(db, default, user.email, "setup_code_used")
        result = {"token": sess.make_identity(
            user.id, user.token_version, org=org.slug, key_generation=default.default_generation,
            scope=sess.TEAM_SCOPE, sso_org_id=issued["sso_org_id"],
        ), "email": user.email, "active_org": org.slug}
        await db.commit()
        return result


async def cli_session_email(session_cookie: str) -> str | None:
    async with database.session_maker() as db:
        user = await user_from_session(session_cookie, db)
        return user.email if user else None


async def issue_cli_token(
    *, user_id: int, email: str, token_version: int, org_ref: str,
    sso_org_id: int | None = None,
) -> dict:
    async with database.session_maker() as db:
        org = await resolve_org(org_ref, db) if org_ref else None
        if sso_org_id is not None and (org is None or org.id != sso_org_id):
            raise IdentityLookupError("sign in separately for this team")
        org_slug = None
        default = None
        if org is not None:
            membership = await db.scalar(select(Membership).where(
                Membership.user_id == user_id, Membership.org_id == org.id,
            ))
            if membership is not None:
                if not await sso_team_allowed(db, membership, sso_org_id):
                    raise IdentityLookupError("sign in through this team's SSO")
                if org.suspended:
                    raise IdentityLookupError("org suspended")
                org_slug = org.slug
                user = await db.get(User, user_id)
                default = await managed_keys.ensure_default_key(db, membership, user) if user else None
                await db.commit()
        result = {
            "email": email,
            "org": org_slug,
            "default_key_id": default.id if default else None,
            "default_key_state": default.state if default else None,
        }
        if default is not None and default.state != managed_keys.ACTIVE:
            return {**result, "token": None, "default_key_state": managed_keys.DISABLED}
        result["token"] = sess.make_identity(
            user_id, token_version, org=org_slug,
            ttl=None if org_slug else sess.BOOTSTRAP_TTL_SECONDS,
            key_generation=default.default_generation if default else None,
            scope=sess.TEAM_SCOPE if org_slug else sess.BOOTSTRAP_SCOPE,
            sso_org_id=sso_org_id,
        )
        return result


async def revoke_identity_tokens(
    user_id: int, *, sso_org_id: int | None = None, expected_tv: int | None = None,
) -> RevokedIdentityTokens:
    async with database.session_maker() as db:
        await lock_user(db, user_id)
        user = await db.get(User, user_id, populate_existing=True)
        if user is None or user.suspended or (expected_tv is not None and user.token_version != expected_tv):
            raise IdentityLookupError
        user.token_version += 1
        await mcp_oauth.revoke_user_grants(user_id, db)
        await db.commit()
        return RevokedIdentityTokens(
            token=sess.make_identity(
                user.id, user.token_version, ttl=sess.BOOTSTRAP_TTL_SECONDS,
                scope=sess.BOOTSTRAP_SCOPE, sso_org_id=sso_org_id,
            ),
            email=user.email,
            session_cookie=sess.make_session(user.id, token_version=user.token_version,
                                             sso_org_id=sso_org_id),
        )


async def end_session(session_cookie: str) -> None:
    """Sign out this one browser session on the server. Its jti is recorded until the cookie's own
    expiry and `user_from_session` refuses it from then on, so a copy of the cookie dies with it.
    The user's other sessions and identity keys are untouched; `revoke_identity_tokens` ends those.
    Only a validly signed, unexpired session is recorded, so a caller cannot grow the table."""
    claims = sess.read_session_claims(session_cookie)
    if claims is None or not claims.get("jti"):
        return
    async with database.session_maker() as db:
        await ratestore.sweep(db, sess.REVOKED_SESSION_NS)
        await ratestore.kv_claim(db, sess.REVOKED_SESSION_NS, claims["jti"],
                                 claims["exp"] - time.time(), {"uid": claims["uid"]})
        await db.commit()


async def _remember_cli_state(state: str, cli: str) -> None:
    async with _cli_store_session() as db:
        db.add(Ephemeral(
            ns=CLI_OAUTH_NS, k=crypto.hash_token(state), v={"login_id": crypto.encrypt(cli)},
            expires_at=_utcnow_naive() + timedelta(seconds=HANDSHAKE_TTL),
        ))
        await db.commit()


async def _consume_cli_state(state: str) -> tuple[str, datetime] | None:
    async with _cli_store_session() as db:
        entry = (await db.execute(delete(Ephemeral).where(
            Ephemeral.ns == CLI_OAUTH_NS, Ephemeral.k == crypto.hash_token(state),
        ).returning(Ephemeral.v, Ephemeral.expires_at)
          .execution_options(synchronize_session=False))).one_or_none()
        result = None
        if entry is not None and entry.expires_at > _utcnow_naive():
            result = (crypto.decrypt(entry.v["login_id"]), entry.expires_at)
        await db.commit()
        return result


async def start_github_login(cli: str, callback_base: Callable[[], str]) -> SocialLoginStart:
    s = get_settings()
    if not s.github_client_id:
        raise SocialLoginError("github_not_configured")
    redirect = f"{callback_base()}/auth/github/callback"
    state = crypto.new_token()
    if cli:  # this is a `treg login` handshake, not a browser session
        await _remember_cli_state(state, cli)
    url = (f"{s.github_authorize_url}?client_id={s.github_client_id}"
           f"&redirect_uri={quote(redirect, safe='')}&scope={quote('read:user user:email')}&state={state}")
    return SocialLoginStart(state=state, url=url)


_HANDOFF_STATE = "handoff."


def google_handoff_target(state: str) -> str | None:
    """The unvalidated page a handoff should return to, or None when `state` is not a handoff."""
    return state.removeprefix(_HANDOFF_STATE) if state.startswith(_HANDOFF_STATE) else None


async def start_google_login(
    cli: str, callback_base: Callable[[], str], *, handoff_to: str | None = None,
) -> SocialLoginStart:
    """`handoff_to` (a page to return to, or "") asks Google to answer without showing a page. The
    callback discards that answer and starts the real login in whichever browser received it."""
    s = get_settings()
    if not s.google_client_id:
        raise SocialLoginError("google_not_configured")
    redirect = f"{callback_base()}/auth/google/callback"
    state, prompt = crypto.new_token(), "select_account"
    if handoff_to is not None:
        state, prompt = _HANDOFF_STATE + handoff_to, "none"
    if cli:  # a `treg login` handshake, not a browser session
        await _remember_cli_state(state, cli)
    url = (f"{s.google_authorize_url}?client_id={s.google_client_id}"
           f"&redirect_uri={quote(redirect, safe='')}&response_type=code"
           f"&scope={quote('openid email profile')}&state={quote(state, safe='')}&prompt={prompt}")
    return SocialLoginStart(state=state, url=url)


async def _social_identity_proven(
    email: str, state: str, door: str, entry_surface: str, account_created_at: str = "",
    client: str = "",
) -> SocialLoginProof | SocialCheckPending:
    """Sign in a verified user now. An address no verified user holds yet waits for the browser
    check, because its first proof is where signup credit is decided."""
    if turnstile.enabled() and get_settings().turnstile_social:
        async with database.session_maker() as db:
            verified = (await db.execute(select(User.email_verified_at).where(
                User.email == norm_email(email)))).scalar_one_or_none()
            if verified is None:
                nonce = crypto.new_token()
                await ratestore.sweep(db, SOCIAL_CHECK_NS)
                await ratestore.kv_put(db, SOCIAL_CHECK_NS, crypto.hash_token(nonce), {
                    "door": door,
                    "login": crypto.encrypt(json.dumps({
                        "email": email, "state": state, "entry_surface": entry_surface,
                        "account_created_at": account_created_at, "client": client,
                    })),
                }, HANDSHAKE_TTL)
                await db.commit()
                return SocialCheckPending(nonce=nonce)
            await db.commit()
    return await _provision_social_user(email, state, door, entry_surface,
                                        account_created_at=account_created_at, client=client)


async def social_check_door(nonce: str) -> str | None:
    """The provider of a login waiting for its browser check, or None when there is none."""
    if not nonce:
        return None
    async with database.session_maker() as db:
        kept = await ratestore.kv_get(db, SOCIAL_CHECK_NS, crypto.hash_token(nonce))
        await db.commit()
    return kept["door"] if kept else None


async def finish_social_check(nonce: str, captcha_token: str, client_ip: str) -> SocialLoginProof:
    """Classify the check once and sign the waiting login in; in enforce only a `pass` keeps the
    signup credit. A per-IP window bounds siteverify calls: past it the token is not sent."""
    async with database.session_maker() as db:
        kept = await ratestore.kv_take(db, SOCIAL_CHECK_NS, crypto.hash_token(nonce)) if nonce else None
        allowed = await ratestore.rate_check(
            db, SOCIAL_CHECK_RATE_NS,
            ratestore.ip_limit(client_ip, SOCIAL_CHECK_MAX_PER_IP, key=f"i:{client_ip}"), OTP_START_WINDOW_S)
        await db.commit()
    if kept is None:
        raise SocialLoginError("check_expired")
    login = json.loads(crypto.decrypt(kept["login"]))
    captcha, promo_eligible = await _check_browser(
        captcha_token if allowed else "", client_ip, kept["door"],
        action=SOCIAL_TURNSTILE_ACTION, refuse=False)
    return await _provision_social_user(
        login["email"], login["state"], kept["door"], login["entry_surface"],
        account_created_at=login["account_created_at"], captcha=captcha, promo_eligible=promo_eligible,
        client=login.get("client", ""))


async def _provision_social_user(
    email: str, state: str, door: str, entry_surface: str = "", *,
    account_created_at: str = "", captcha: str = "", promo_eligible: bool = True,
    client: str = "", source: str = "",
) -> SocialLoginProof:
    created: set[int] = set()
    proven: set[int] = set()
    async with database.session_maker() as db:
        try:
            user = await signup.find_or_create_user(
                db, email, door=door, created=created, verified=True, proven=proven,
                promo_eligible=promo_eligible, signup_source=source,
            )  # first login creates only the user
        except signup.MachineIdentityError as exc:
            raise SocialLoginError("machine_identity") from exc
        except signup.BlockedEmailError as exc:  # a Google/GitHub account on a listed domain
            raise SocialLoginError("blocked_domain") from exc
        if user.suspended:  # a banned account may prove its email but must not receive a live session
            raise SocialLoginError("suspended")
        await db.commit()
        if proven:
            await signup.grant_signup_promo_on_proof(user.id)
        # Browser session OR `treg login` handshake - both go through the /login team picker.
        cli_state = await _consume_cli_state(state) if state else None
        if user.id in proven:
            logging.getLogger("treg").info(
                "event=social_signup door=%s captcha=%s promo=%s account_age_days=%s",
                door, captcha or "-", promo_eligible, _age_days(account_created_at))
        signup.track_signup(user, created, door, entry_surface, captcha=captcha,
                            client=client or ("cli_browser" if cli_state is not None else "browser"),
                            source=source)
        return SocialLoginProof(user=user, cli_state=cli_state)


def _age_days(created_at: str) -> str:
    """Whole days since a provider's ISO-8601 account creation time, or `-` when it gave none."""
    try:
        born = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return "-"
    if born.tzinfo is None:
        return "-"
    return str((datetime.now(timezone.utc) - born).days)


async def complete_github_login(
    client_factory: Callable[[], Any], code: str, state: str, cookie_state: str,
    callback_base: Callable[[], str], *, entry_surface: str = "",
) -> SocialLoginProof | SocialCheckPending:
    if not code or not state or state != cookie_state:
        raise SocialLoginError("bad_state")
    client = client_factory()
    s = get_settings()
    try:
        tok = (await client.post(
            s.github_token_url, headers={"Accept": "application/json"},
            data={"client_id": s.github_client_id, "client_secret": s.github_client_secret,
                  "code": code, "redirect_uri": f"{callback_base()}/auth/github/callback"},
        )).json()
        access = tok.get("access_token")
        if not access:
            raise SocialLoginError("github_no_access_token")
        email, created_at = await _github_identity(client, access)
    except SocialLoginError:
        raise
    except Exception as exc:
        print(f"[auth] github callback error: {exc}")  # keep internals server-side, not in the response
        raise SocialLoginError("callback_failed") from exc
    return await _social_identity_proven(email, state, "github", entry_surface, created_at)


async def _github_identity(client: Any, access: str) -> tuple[str, str]:
    """The verified email and account creation time behind a GitHub access token."""
    s = get_settings()
    gh = {"Authorization": f"Bearer {access}", "Accept": "application/json", "User-Agent": "treg"}
    prof = (await client.get(f"{s.github_api_url}/user", headers=gh)).json()
    email = prof.get("email")
    if not email:
        emails = (await client.get(f"{s.github_api_url}/user/emails", headers=gh)).json()
        if isinstance(emails, list):
            email = (next((e["email"] for e in emails if e.get("primary") and e.get("verified")), None)
                     or next((e["email"] for e in emails if e.get("verified")), None))
    if not email:
        raise SocialLoginError("github_no_verified_email")
    return email, str(prof.get("created_at") or "")


GITHUB_DEVICE_NS = "github_device"
GITHUB_DEVICE_RATE_NS = "github_device_rate"
GITHUB_DEVICE_START_MAX_PER_IP = 30  # device codes from one IP per OTP window
GITHUB_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
GITHUB_VERIFICATION_URI = "https://github.com/login/device"
_SOURCE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def signup_source(raw: str | None) -> str:
    """A caller-named signup source (`last30days`), kept only when it is a short slug."""
    value = (raw or "").strip().lower()
    return value if _SOURCE_RE.fullmatch(value) else ""


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return min(max(int(value), low), high)
    except (TypeError, ValueError):
        return default


async def start_github_device_login(
    client_factory: Callable[[], Any], client_ip: str, source: str = "",
) -> dict:
    """Start GitHub's device flow for `treg login --github`. The device code stays server-side;
    the terminal holds only an opaque login id and the code the person types on github.com."""
    s = get_settings()
    client_id = s.github_device_client_id or s.github_client_id
    if not client_id:
        raise SocialLoginError("github_not_configured")
    async with database.session_maker() as db:
        allowed = await ratestore.rate_check(
            db, GITHUB_DEVICE_RATE_NS,
            ratestore.ip_limit(client_ip, GITHUB_DEVICE_START_MAX_PER_IP, key=f"i:{client_ip}"),
            OTP_START_WINDOW_S)
        await db.commit()
    if not allowed:
        raise SocialLoginError("rate_limited")
    try:
        got = (await client_factory().post(
            s.github_device_code_url, headers={"Accept": "application/json"},
            data={"client_id": client_id, "scope": "read:user user:email"})).json()
    except Exception as exc:
        print(f"[auth] github device start error: {exc}")
        raise SocialLoginError("callback_failed") from exc
    if not isinstance(got, dict):
        raise SocialLoginError("callback_failed")
    if got.get("error") == "device_flow_disabled":
        raise SocialLoginError("github_not_configured")
    device_code, user_code = got.get("device_code"), got.get("user_code")
    if not isinstance(device_code, str) or not isinstance(user_code, str) or not device_code or not user_code:
        raise SocialLoginError("callback_failed")
    expires_in = _bounded_int(got.get("expires_in"), 900, 60, 900)
    interval = _bounded_int(got.get("interval"), 5, 5, 30)
    login_id = _secrets.token_urlsafe(18)
    await _prune_handshakes()
    async with _cli_store_session() as db:
        db.add(Ephemeral(
            ns=GITHUB_DEVICE_NS, k=crypto.hash_token(login_id),
            v={"device_code": crypto.encrypt(device_code), "source": signup_source(source)},
            expires_at=_utcnow_naive() + timedelta(seconds=expires_in),
        ))
        await db.commit()
    return {"login_id": login_id, "user_code": user_code, "verification_uri": GITHUB_VERIFICATION_URI,
            "interval": interval, "expires_in": expires_in}


async def _forget_device_login(key: str) -> bool:
    """Delete a device login; True only for the caller whose delete removed it."""
    async with _cli_store_session() as db:
        gone = (await db.execute(delete(Ephemeral).where(
            Ephemeral.ns == GITHUB_DEVICE_NS, Ephemeral.k == key,
        ).returning(Ephemeral.k).execution_options(synchronize_session=False))).one_or_none()
        await db.commit()
        return gone is not None


async def poll_github_device_login(client_factory: Callable[[], Any], login_id: str) -> dict:
    """Ask GitHub once whether the person approved; on approval sign them in exactly once.

    No database connection is held while GitHub answers."""
    key = crypto.hash_token(login_id)
    async with _cli_store_session() as db:
        entry = await db.get(Ephemeral, (GITHUB_DEVICE_NS, key))
        if entry is None or entry.expires_at <= _utcnow_naive():
            raise SocialLoginError("device_expired")
        device_code = crypto.decrypt(entry.v["device_code"])
        source = entry.v.get("source", "")
    s = get_settings()
    client = client_factory()
    try:
        tok = (await client.post(
            s.github_token_url, headers={"Accept": "application/json"},
            data={"client_id": s.github_device_client_id or s.github_client_id,
                  "device_code": device_code, "grant_type": GITHUB_DEVICE_GRANT})).json()
    except Exception as exc:
        print(f"[auth] github device poll error: {exc}")
        raise SocialLoginError("callback_failed") from exc
    if not isinstance(tok, dict):
        raise SocialLoginError("callback_failed")
    error = tok.get("error")
    if error == "authorization_pending":
        return {"status": "pending"}
    if error == "slow_down":
        return {"status": "pending", "interval": _bounded_int(tok.get("interval"), 10, 5, 60)}
    access = tok.get("access_token")
    if not access:
        await _forget_device_login(key)
        raise SocialLoginError("device_denied" if error == "access_denied" else "device_expired")
    if not await _forget_device_login(key):
        raise SocialLoginError("device_expired")  # a concurrent poll already signed this one in
    try:
        email, created_at = await _github_identity(client, access)
    except SocialLoginError:
        raise
    except Exception as exc:
        print(f"[auth] github device identity error: {exc}")
        raise SocialLoginError("callback_failed") from exc
    proof = await _provision_social_user(
        email, "", "github", account_created_at=created_at, captcha="device",
        promo_eligible=_account_older_than(created_at, s.github_device_min_account_age_days),
        client="cli_github", source=source)
    user = proof.user
    return {"status": "ok", "email": user.email, "token": sess.make_identity(
        user.id, user.token_version, ttl=sess.BOOTSTRAP_TTL_SECONDS, scope=sess.BOOTSTRAP_SCOPE),
        "session_cookie": sess.make_session(user.id, token_version=user.token_version)}


def _account_older_than(created_at: str, days: int) -> bool:
    """Whether a provider's ISO-8601 account creation time is at least `days` old; an absent or
    unreadable time counts as new."""
    if days <= 0:
        return True
    age = _age_days(created_at)
    return age.isdigit() and int(age) >= days


async def complete_google_login(
    client_factory: Callable[[], Any], code: str, state: str, cookie_state: str,
    callback_base: Callable[[], str], *, entry_surface: str = "",
) -> SocialLoginProof | SocialCheckPending:
    if not code or not state or state != cookie_state:
        raise SocialLoginError("bad_state")
    client = client_factory()
    s = get_settings()
    try:
        tok = (await client.post(
            s.google_token_url, headers={"Accept": "application/json"},
            data={"client_id": s.google_client_id, "client_secret": s.google_client_secret,
                  "code": code, "grant_type": "authorization_code",
                  "redirect_uri": f"{callback_base()}/auth/google/callback"},
        )).json()
        access = tok.get("access_token")
        if not access:
            raise SocialLoginError("google_no_access_token")
        prof = (await client.get(
            s.google_userinfo_url,
            headers={"Authorization": f"Bearer {access}", "Accept": "application/json"})).json()
        email = prof.get("email")
        if not email:
            raise SocialLoginError("google_no_email")
        # Identity is keyed by email, so we must only trust a VERIFIED one — else an unverified Google
        # address equal to a victim's registered email would resolve to the victim (account takeover).
        # (Google's userinfo returns email_verified; the GitHub door already filters for verified.)
        if not prof.get("email_verified"):
            raise SocialLoginError("google_unverified_email")
    except SocialLoginError:
        raise
    except Exception as exc:
        print(f"[auth] google callback error: {exc}")  # keep internals server-side, not in the response
        raise SocialLoginError("callback_failed") from exc
    return await _social_identity_proven(email, state, "google", entry_surface)


def start_google_one_tap() -> tuple[str, str]:
    """(client id, nonce) for one prompt. The browser keeps the nonce in a cookie and Google signs it
    into the ID token, so a token from another browser cannot sign this one in."""
    s = get_settings()
    if not (s.google_one_tap and s.google_client_id):
        raise SocialLoginError("one_tap_off")
    return s.google_client_id, crypto.new_token()


async def complete_google_one_tap(
    client_factory: Callable[[], Any], credential: str, cookie_nonce: str, *, entry_surface: str = "",
) -> SocialLoginProof | SocialCheckPending:
    s = get_settings()
    if not (s.google_one_tap and s.google_client_id):
        raise SocialLoginError("one_tap_off")
    if not cookie_nonce:
        raise SocialLoginError("bad_state")
    try:
        claims = await google_id_token.verify(client_factory(), credential, client_id=s.google_client_id)
    except google_id_token.InvalidIdToken as exc:
        raise SocialLoginError("bad_state") from exc
    except google_id_token.KeysUnavailable as exc:
        logging.getLogger("treg").warning("event=google_keys_unavailable error=%s", exc)
        raise SocialLoginError("callback_failed") from exc
    if not hmac.compare_digest(str(claims.get("nonce") or "").encode(), cookie_nonce.encode()):
        raise SocialLoginError("bad_state")
    if not claims.get("email"):
        raise SocialLoginError("google_no_email")
    if claims.get("email_verified") is not True:
        raise SocialLoginError("google_unverified_email")
    return await _social_identity_proven(claims["email"], "", "google", entry_surface, client="one_tap")


async def current_identity(x_treg_token: str, session_cookie: str) -> CurrentIdentity:
    async with database.session_maker() as db:
        identity = await read_credential(x_treg_token, session_cookie, db)
        if identity is None or identity.user.suspended:
            raise IdentityLookupError
        user, membership, key = identity.user, identity.membership, identity.api_key
        if membership is not None and not await sso_team_allowed(db, membership, identity.sso_org_id):
            raise TeamSSORequired("sign in through this team's SSO")
        org = identity.org
        if membership is not None and org is None:
            org = await db.get(Org, membership.org_id)
        if key is not None:
            usage = managed_keys.last_used_snapshot(key)
            await db.commit()
            managed_keys.touch(usage)
        return CurrentIdentity(
            email=user.email,
            avatar_key=user.avatar_key,
            review_offers=user.review_offers_off_at is None,
            onboarded=user.onboarded,
            github=bool(get_settings().github_client_id),
            org_id=membership.org_id if membership else None,
            org=org.slug if org else None,
            role=membership.role if membership else None,
            is_person=identity.is_person,
            user_id=user.id,
        )


async def signup_credit_of(user_id: int) -> str | None:
    """`promotions.signup_credit_state` for `GET /auth/me`. Not part of `current_identity`, which
    every MCP call resolves."""
    async with database.session_maker() as db:
        return await signup_credit_state(db, user_id)


async def _live_invite_by_email_token(db: AsyncSession, t: str) -> Invite | None:
    """Resolve an emailed invite-link token to a live invite: pending, unexpired, unconsumed
    (email_token_hash is nulled on first use), and not pointing at a platform-locked org."""
    t = (t or "").strip()
    if not t:
        return None
    invite = (await db.execute(select(Invite).where(Invite.email_token_hash == crypto.hash_token(t)))
              ).scalar_one_or_none()
    if (invite is None or invite.status != "pending"
            or (invite.expires_at is not None and _as_naive(invite.expires_at) < _utcnow_naive())):
        return None
    org = await db.get(Org, invite.org_id)
    if org is None or org.suspended:
        return None
    return invite


async def invite_signin_landing(email_token: str, code: str) -> InviteCodePrefill:
    async with database.session_maker() as db:
        if email_token:
            invite = await _live_invite_by_email_token(db, email_token)
            if invite is None:
                raise InviteSigninError("expired")
            return InviteCodePrefill(email=invite.email)
        code = (code or "").strip()
        invite = (await db.execute(select(Invite).where(Invite.code_hash == crypto.hash_token(code)))
                  ).scalar_one_or_none() if code else None
        if (invite is None or invite.status != "pending"
                or (invite.expires_at is not None and _as_naive(invite.expires_at) < _utcnow_naive())):
            raise InviteSigninError("expired")
        return InviteCodePrefill(email=invite.email)


async def register_oauth_client(
    *, client_name: str, redirect_uris: list[str], client_uri: str, logo_uri: str, scope: str,
) -> dict:
    uris = [u for u in redirect_uris if mcp_oauth.valid_redirect_uri(u)]
    if not uris:
        raise OAuthServerError(
            "invalid_redirect_uri",
            "at least one https redirect_uri is required (http is accepted only for 127.0.0.1 / localhost, for CLI clients)",
        )
    async with database.session_maker() as db:
        client = OAuthClient(
            client_id=mcp_oauth.new_client_id(), kind="dcr",
            client_name=(client_name or "unnamed client")[:200],
            client_uri=client_uri[:500], logo_uri=logo_uri[:500],
            redirect_uris=uris[:20], scope=scope[:200])
        db.add(client)
        await db.commit()
        return {
            "client_id": client.client_id,
            "client_id_issued_at": int(client.created_at.timestamp()),
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }


def _sheets_client() -> OAuthClient | None:
    """"treg for Sheets", the first-party public client of the Google Sheets add-on. Not a table row:
    its redirect URIs come from `sheets_redirect_uris`, so a new Apps Script id is a setting. It
    exists only while `/table/` is on and at least one redirect URI is set."""
    s = get_settings()
    uris = [u.strip() for u in s.sheets_redirect_uris.split(",") if u.strip()]
    uris = [u for u in uris if mcp_oauth.valid_redirect_uri(u)]
    if not s.table_enabled or not uris:
        return None
    return OAuthClient(client_id=mcp_oauth.SHEETS_CLIENT_ID, kind="first_party",
                       client_name="treg for Sheets", client_uri="", logo_uri="",
                       redirect_uris=uris, scope=mcp_oauth.SHEETS_SCOPE)


def _m365_client() -> OAuthClient | None:
    """"Microsoft 365 Copilot", the first-party confidential client of treg's declarative agent.
    Not a table row: its one redirect URI is Microsoft's, and it exists only while
    `m365_client_secret` is set."""
    if not get_settings().m365_client_secret:
        return None
    return OAuthClient(client_id=mcp_oauth.M365_CLIENT_ID, kind="first_party",
                       client_name=_FIRST_PARTY_NAMES[mcp_oauth.M365_CLIENT_ID], client_uri="",
                       logo_uri="", redirect_uris=[mcp_oauth.M365_REDIRECT_URI], scope="")


def _vendor_console_client() -> OAuthClient | None:
    """The vendor console, a first-party confidential client that only reads who signed in. Not a
    table row: it exists only while both its secret and its one redirect URI are set."""
    s = get_settings()
    uri = s.vendor_console_redirect_uri.strip()
    if not s.vendor_console_client_secret or not mcp_oauth.valid_redirect_uri(uri):
        return None
    return OAuthClient(client_id=mcp_oauth.VENDOR_CONSOLE_CLIENT_ID, kind="first_party",
                       client_name=_FIRST_PARTY_NAMES[mcp_oauth.VENDOR_CONSOLE_CLIENT_ID],
                       client_uri="", logo_uri="", redirect_uris=[uri],
                       scope=mcp_oauth.VENDOR_CONSOLE_SCOPE)


_FIRST_PARTY_NAMES = {mcp_oauth.SHEETS_CLIENT_ID: "treg for Sheets",
                      mcp_oauth.M365_CLIENT_ID: "Microsoft 365 Copilot",
                      mcp_oauth.VENDOR_CONSOLE_CLIENT_ID: "treg vendor console"}


def _authenticate_client(issued_to: str, client_secret: str) -> None:
    """A confidential client proves itself with its secret on every token request; a public client
    has none, its code is bound by PKCE, and a secret it sends is ignored."""
    if mcp_oauth.client_secret_matches(issued_to, client_secret) is False:
        raise OAuthServerError("invalid_client", "client authentication failed", status=401)


async def _resolve_oauth_client(client_id: str, db: AsyncSession) -> OAuthClient | None:
    """One client row, whichever door it came through.

    A registered client is a lookup. A client_id that is an https URL is a metadata document: fetched
    on first sight, cached as a row, and refreshed when stale — documents change, and a cache that
    never expires would pin a client to redirect URIs it has since retired.
    """
    if client_id == mcp_oauth.SHEETS_CLIENT_ID:
        return _sheets_client()
    if client_id == mcp_oauth.M365_CLIENT_ID:
        return _m365_client()
    if client_id == mcp_oauth.VENDOR_CONSOLE_CLIENT_ID:
        return _vendor_console_client()
    row = (await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
           ).scalar_one_or_none()
    fresh_enough = row is not None and (
        row.kind != "cimd" or (row.refreshed_at is not None and
                               (datetime.now(timezone.utc).replace(tzinfo=None) - row.refreshed_at
                                ).total_seconds() < mcp_oauth.CIMD_REFRESH_S))
    if fresh_enough:
        return row
    if not client_id.startswith("https://"):
        return row  # a dcr client we do not know is simply unknown
    await db.commit()  # the metadata fetch below holds no pooled connection
    doc = await mcp_oauth.fetch_client_id_metadata(client_id)
    if doc is None:
        return row  # keep a stale copy over nothing: a transient fetch failure is not a revocation
    return await _store_cimd_client(client_id, doc, db)


async def _store_cimd_client(client_id: str, doc: dict, db: AsyncSession) -> OAuthClient:
    """Write a fetched document onto its row. Two first sights of one client_id may both insert;
    the loser of the unique constraint updates the winner's row instead."""
    for attempt in range(2):
        row = (await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
               ).scalar_one_or_none()
        if row is None:
            row = OAuthClient(client_id=client_id, kind="cimd")
            db.add(row)
        row.kind, row.refreshed_at = "cimd", datetime.now(timezone.utc).replace(tzinfo=None)
        row.client_name, row.client_uri = doc["client_name"], doc["client_uri"]
        row.logo_uri, row.redirect_uris, row.scope = doc["logo_uri"], doc["redirect_uris"], doc["scope"]
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            if attempt:
                raise
            continue
        await db.refresh(row)
        return row
    raise AssertionError("unreachable")


_RETIRED_CONNECTOR = "the legacy /mcp/v2/ connector has been retired; reconnect using /mcp/"


def _wrong_resource(resource: str) -> str | None:
    if not resource or mcp_oauth.normalize_resource(resource) in mcp_oauth.mcp_resource_audiences():
        return None
    return (f"this server issues tokens for {mcp_oauth.mcp_resource_url()} only "
            "— use the `resource` value from /.well-known/oauth-protected-resource")


def _client_resource(client: OAuthClient, resource: str) -> str:
    """The resource a grant is for, checked against the client: "treg for Sheets" gets the `/table`
    resource and nothing else, and no other client may ask for it. A Sheets token names a person
    with several teams, so it must never be minted for a client the owner has not reviewed."""
    if client.client_id == mcp_oauth.SHEETS_CLIENT_ID:
        if resource and not mcp_oauth.is_sheets_resource(resource):
            raise _redirect_refusal("invalid_target",
                                    f"treg for Sheets issues tokens for {mcp_oauth.sheets_resource_url()} only")
        return mcp_oauth.sheets_resource_url()
    if mcp_oauth.is_sheets_resource(resource):
        raise _redirect_refusal("invalid_target", "this resource is only for treg for Sheets")
    if client.client_id == mcp_oauth.VENDOR_CONSOLE_CLIENT_ID:
        if resource and not mcp_oauth.is_vendor_console_resource(resource):
            raise _redirect_refusal(
                "invalid_target",
                f"the vendor console issues tokens for {mcp_oauth.vendor_console_resource_url()} only")
        return mcp_oauth.vendor_console_resource_url()
    if mcp_oauth.is_vendor_console_resource(resource):
        raise _redirect_refusal("invalid_target", "this resource is only for the vendor console")
    if (bad_target := _wrong_resource(resource)) is not None:
        raise _redirect_refusal("invalid_target", bad_target)
    return mcp_oauth.normalize_resource(resource) if resource else mcp_oauth.mcp_resource_url()


def _granted_scope(client: OAuthClient, requested: str) -> str:
    if client.client_id == mcp_oauth.SHEETS_CLIENT_ID:
        return requested
    if client.client_id == mcp_oauth.VENDOR_CONSOLE_CLIENT_ID:
        return mcp_oauth.VENDOR_CONSOLE_SCOPE
    return mcp_oauth.granted_mcp_scope(requested)


def _same_mcp_resource(a: str, b: str) -> bool:
    """Whether two `resource` values name this same MCP server. Exact match, slash-variant match,
    or BOTH normalize into the canonical+legacy audience set — the domain move renamed the
    resource without changing it, so a grant consented on one name must stay exchangeable and
    refreshable by a client re-based onto the other (in either direction)."""
    na, nb = mcp_oauth.normalize_resource(a), mcp_oauth.normalize_resource(b)
    if a == b or na == nb:
        return True
    audiences = mcp_oauth.mcp_resource_audiences()
    return na in audiences and nb in audiences


async def _authorize_request(client_id: str, redirect_uri: str, resource: str, scope: str,
                             db: AsyncSession) -> OAuthClient:
    """Validate the client and redirect before any refusal is allowed to redirect.

    Order matters and is deliberate: identify the client and its redirect FIRST, because until both
    are known-good there is nowhere safe to send an error. Everything after that can be reported to
    the client properly.
    """
    client = await _resolve_oauth_client(client_id, db) if client_id else None
    if client is None:
        raise OAuthServerError(
            "invalid_client",
            "unknown client_id — register first, or serve a client-id metadata document",
        )
    if not mcp_oauth.redirect_uri_allowed(client, redirect_uri):
        # NOT a redirect: we do not bounce errors to a URI the client has not proven is theirs.
        raise OAuthServerError(
            "invalid_request",
            "redirect_uri does not exactly match one registered for this client",
        )
    if mcp_oauth.is_legacy_v2_resource(resource, scope):
        raise _redirect_refusal("invalid_target", _RETIRED_CONNECTOR)
    return client


def _redirect_refusal(error: str, description: str) -> OAuthServerError:
    return OAuthServerError(error, description, redirect=True)


async def prepare_oauth_authorization(
    *, client_id: str, redirect_uri: str, response_type: str, code_challenge: str,
    code_challenge_method: str, resource: str, scope: str, session_cookie: str,
) -> OAuthAuthorizationView | None:
    async with database.session_maker() as db:
        client = await _authorize_request(client_id, redirect_uri, resource, scope, db)
        if response_type != "code":
            raise _redirect_refusal(
                "unsupported_response_type", "only the authorization code flow is supported",
            )
        if not code_challenge or code_challenge_method != "S256":
            raise _redirect_refusal(
                "invalid_request", "PKCE with code_challenge_method=S256 is required",
            )
        _client_resource(client, resource)
        granted = _granted_scope(client, scope)

        user = await user_from_session(session_cookie, db)
        if user is None:
            return None

        from .call import allowance as call_allowance
        sso_org_id = (sess.read_session_claims(session_cookie) or {}).get("sso_org_id")
        memberships = (await db.execute(
            select(Membership).where(Membership.user_id == user.id))).scalars().all()
        usable = []
        for membership in memberships:
            org = await db.get(Org, membership.org_id)
            if org is not None and not org.suspended and await sso_team_allowed(db, membership, sso_org_id):
                usable.append((membership.role, org.id, org.slug))
        # The read ends before the store is asked for the counters: a slow store must not keep
        # this session's connection.
        await db.commit()
        offers = await call_allowance.counter_offers(org_id for _, org_id, _ in usable)
        # The BALANCE belongs on this list. Choosing a team here decides which balance the
        # client spends for the life of the grant, and a list of slugs makes the one question
        # that matters - "which of these can actually pay?" - invisible at the moment of choosing.
        teams = [{"org_id": org_id, "slug": slug, "role": role,
                  "balance_usd": round(await call_allowance.spendable(db, org_id, offers[org_id]) / 1_000_000, 4)}
                 for role, org_id, slug in usable]
        new_team = (first_run.team_names(user.email)[0]
                    if _first_team_due(client, user, memberships, sso_org_id) else "")
        if not teams and not new_team:
            raise _redirect_refusal(
                "access_denied", "this account is not a member of any team",
            )
        return OAuthAuthorizationView(
            client_id=client.client_id,
            client_name=client.client_name,
            client_uri=client.client_uri,
            client_kind=client.kind,
            user_email=user.email,
            teams=teams,
            scope=granted,
            new_team=new_team,
        )


def _first_team_due(client: OAuthClient, user: User, memberships: list, sso_org_id: int | None) -> bool:
    """A brand-new account reaches consent before the dashboard has made its first team (the parked
    authorization resumes straight after sign-in), so consent makes it, as the dashboard would."""
    return (not memberships and not user.onboarded and sso_org_id is None
            and client.client_id != mcp_oauth.SHEETS_CLIENT_ID)


class ApprovedAuthorization(NamedTuple):
    code: str
    created_team: bool


async def approve_oauth_authorization(
    *, decision: str, client_id: str, redirect_uri: str, response_type: str, scope: str,
    code_challenge: str, code_challenge_method: str, resource: str, org_id: int,
    session_cookie: str, ad_cookie: str = "", utm_cookie: str = "", referral_cookie: str = "",
    affiliate_cookie: str = "", ref_code: str = "", client_country: str = "", promo_cookie: str = "",
) -> ApprovedAuthorization:
    created_team = False
    async with database.session_maker() as db:
        client = await _authorize_request(client_id, redirect_uri, resource, scope, db)
        if decision != "allow":
            # Cancel is a real answer and the client is entitled to hear it, rather than hang.
            raise _redirect_refusal("access_denied", "the user declined")
        effective_resource = _client_resource(client, resource)
        if not code_challenge or code_challenge_method != "S256":
            raise _redirect_refusal(
                "invalid_request", "PKCE with code_challenge_method=S256 is required",
            )

        user = await user_from_session(session_cookie, db)
        if user is None:
            raise OAuthServerError("access_denied", "not signed in", status=401)
        sso_org_id = (sess.read_session_claims(session_cookie) or {}).get("sso_org_id")
        memberships = (await db.execute(
            select(Membership).where(Membership.user_id == user.id))).scalars().all()
        first_team_due = not org_id and _first_team_due(client, user, memberships, sso_org_id)
    if first_team_due:
        # Outside the session above: the first run opens and commits its own.
        try:
            made = await first_run.first_team(user, ad_cookie=ad_cookie, utm_cookie=utm_cookie,
                                              referral_cookie=referral_cookie,
                                              affiliate_cookie=affiliate_cookie,
                                              ref_code=ref_code, client_country=client_country,
                                              promo_cookie=promo_cookie)
        except signup.SignupError as exc:
            raise _redirect_refusal("access_denied", f"could not create your team ({exc.kind})") from exc
        org_id = made.get("org_id") or 0
        created_team = bool(made.get("created"))
    async with database.session_maker() as db:
        await lock_user(db, user.id)
        user = await user_from_session(session_cookie, db)
        if user is None:
            raise OAuthServerError("access_denied", "not signed in", status=401)
        if client.client_id in (mcp_oauth.SHEETS_CLIENT_ID, mcp_oauth.VENDOR_CONSOLE_CLIENT_ID) and not org_id:
            # A Sheets grant names no team at consent: each request picks one with X-Treg-Org. The
            # token still carries a DEFAULT team, the person's first, for a request that names none.
            # The vendor console's token is the person's too: it lists every team they may use.
            candidates = (await db.execute(select(Membership).where(Membership.user_id == user.id)
                                           .order_by(Membership.id))).scalars().all()
            org_id = 0
            for candidate in candidates:
                if await sso_team_allowed(db, candidate, sso_org_id):
                    org_id = candidate.org_id
                    break
        # The chosen team must be one this user actually belongs to — the field is client-supplied.
        membership = (await db.execute(select(Membership).where(
            Membership.user_id == user.id, Membership.org_id == org_id))).scalar_one_or_none()
        if membership is None:
            raise _redirect_refusal("access_denied", "choose a team you are a member of")
        if not await sso_team_allowed(db, membership, sso_org_id):
            raise _redirect_refusal("access_denied", "sign in through this team's SSO")

        code = OAuthCode(
            code=_secrets.token_urlsafe(32), client_id=client.client_id, user_id=user.id, org_id=org_id,
            redirect_uri=redirect_uri, code_challenge=code_challenge,
            resource=effective_resource,
            scope=_granted_scope(client, scope),
            sso_org_id=sso_org_id,
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
            + timedelta(seconds=AUTH_CODE_TTL_S))
        db.add(code)
        await db.commit()
        return ApprovedAuthorization(code.code, created_team)


_MEMBERSHIP_ENDED = "the account behind this grant is no longer a member of its team — sign in again"


async def _refresh_grant(*, refresh_token: str, client_id: str, resource: str,
                         client_secret: str, scope: str = "") -> dict:
    """Rotate a refresh token and issue access for the family's current team."""
    async with database.session_maker() as db:
        lookup = select(OAuthRefresh).where(OAuthRefresh.token_hash == crypto.hash_token(refresh_token))
        row = (await db.execute(lookup)).scalar_one_or_none() if refresh_token else None
        if row is not None:
            _authenticate_client(row.client_id, client_secret)
            # Hosted Claude repeats the retired resource and reconnects only on invalid_grant.
            if mcp_oauth.is_legacy_v2_resource(row.resource, row.scope):
                raise OAuthServerError("invalid_grant", _RETIRED_CONNECTOR)
        if mcp_oauth.is_legacy_v2_resource(resource, scope):
            raise OAuthServerError("invalid_target", _RETIRED_CONNECTOR)
        if not refresh_token:
            raise OAuthServerError("invalid_request", "refresh_token is required")
        if row is None:
            raise OAuthServerError("invalid_grant", "unknown refresh token")

        await lock_user(db, row.user_id)
        row = (await db.execute(lookup.execution_options(populate_existing=True))).scalar_one_or_none()
        if row is None:
            raise OAuthServerError("invalid_grant", "unknown refresh token")
        if row.retired_at is not None:
            if row.retired_reason == mcp_oauth.MEMBERSHIP_ENDED_REASON:
                raise OAuthServerError("invalid_grant", _MEMBERSHIP_ENDED)
            killed = (await revoke_refresh_family(row.family_id, "reuse detected", db)
                      if row.retired_reason == mcp_oauth.ROTATED_REASON else 0)
            if not killed:
                raise OAuthServerError("invalid_grant", "Grant revoked. Sign in again.")
            await db.commit()
            # `CallRecord` has no column for the family or the kill count; audit drops unknown
            # telemetry keys with a warning on every occurrence, so they go to the log instead.
            logging.getLogger("treg.auth").warning(
                "refresh token reuse: family %s revoked (%s grants)", row.family_id, killed)
            audit.record_call(org_id=row.org_id, user_email="", tool_name="oauth.refresh_reuse",
                              method="POST", path="/oauth/token", status_code=400, client="",
                              refused_by="auth")
            raise OAuthServerError(
                "invalid_grant",
                "this refresh token was already used — the grant has been revoked, sign in again",
            )

        if not refresh_is_live(row):
            raise OAuthServerError("invalid_grant", "refresh token expired")
        if client_id and client_id != row.client_id:
            raise OAuthServerError("invalid_grant", "refresh token was issued to a different client")
        if resource and not _same_mcp_resource(resource, row.resource):
            raise OAuthServerError(
                "invalid_target", "resource does not match the one that was consented to",
            )

        user = await db.get(User, row.user_id)
        if user is None or user.suspended:
            raise OAuthServerError(
                "invalid_grant", "the account behind this grant is no longer active",
            )
        grant = await ensure_grant(row.family_id, db)
        if grant is None:
            raise OAuthServerError("invalid_grant", "unknown refresh token")
        live_org_id = grant.current_org_id
        org = await db.get(Org, live_org_id)
        if org is None or org.suspended:
            raise OAuthServerError(
                "invalid_grant", "the team on this grant is no longer available",
            )
        still_in = (await db.execute(select(Membership).where(
            Membership.user_id == row.user_id, Membership.org_id == live_org_id))).scalar_one_or_none()
        sso_org_id = grant.sso_org_id
        if still_in is None and mcp_oauth.is_sheets_resource(row.resource):
            still_in = await mcp_oauth.move_sheets_default(db, row.user_id, grant)
            live_org_id = grant.current_org_id
        if still_in is None:
            await revoke_refresh_family(row.family_id, mcp_oauth.MEMBERSHIP_ENDED_REASON, db)
            await db.commit()
            raise OAuthServerError("invalid_grant", _MEMBERSHIP_ENDED)
        if not await sso_team_allowed(db, still_in, sso_org_id):
            await revoke_refresh_family(row.family_id, "SSO policy", db)
            await db.commit()
            raise OAuthServerError("invalid_grant", "sign in through this team's SSO again")

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        row.retired_at, row.retired_reason = now, mcp_oauth.ROTATED_REASON
        db.add(row)
        replacement = await issue_refresh(family_id=row.family_id, client_id=row.client_id,
                                           user_id=row.user_id, org_id=live_org_id,
                                           resource=row.resource, scope=row.scope, db=db)
        access = mcp_oauth.make_access_token(
            user_id=row.user_id, org_id=live_org_id, scope=row.scope,
            audience=mcp_oauth.normalize_resource(row.resource),  # heal pre-normalization spellings
            token_version=user.token_version, sso_org_id=sso_org_id)
        await db.commit()
        return {"access_token": access, "token_type": "Bearer",
                "expires_in": mcp_oauth.ACCESS_TTL_SECONDS, "scope": row.scope,
                "refresh_token": replacement}


async def _validate_oauth_code(
    row: OAuthCode, db: AsyncSession, *, client_id: str, client_secret: str,
    redirect_uri: str, code_verifier: str, resource: str,
) -> User:
    if row.expires_at < datetime.now(timezone.utc).replace(tzinfo=None):
        raise OAuthServerError("invalid_grant", "code expired")
    if client_id and client_id != row.client_id:
        raise OAuthServerError("invalid_grant", "code was issued to a different client")
    _authenticate_client(row.client_id, client_secret)
    if redirect_uri != row.redirect_uri:
        raise OAuthServerError(
            "invalid_grant", "redirect_uri does not match the one the code was issued for",
        )
    if not mcp_oauth.verify_pkce(code_verifier, row.code_challenge):
        raise OAuthServerError(
            "invalid_grant", "code_verifier does not match the code_challenge",
        )
    if resource and not _same_mcp_resource(resource, row.resource):
        raise OAuthServerError(
            "invalid_target", "resource does not match the one that was consented to",
        )

    user = await db.get(User, row.user_id)
    if user is None or user.suspended:
        raise OAuthServerError(
            "invalid_grant", "the account behind this grant is no longer active",
        )
    member = (await db.execute(select(Membership).where(
        Membership.user_id == row.user_id, Membership.org_id == row.org_id))).scalar_one_or_none()
    if member is None or not await sso_team_allowed(db, member, row.sso_org_id):
        raise OAuthServerError("invalid_grant", "sign in through this team's SSO again")
    return user


async def exchange_oauth_token(
    *, grant_type: str, code: str, redirect_uri: str, client_id: str, code_verifier: str,
    resource: str, refresh_token: str, client_secret: str = "", scope: str = "",
) -> dict:
    if grant_type == "refresh_token":
        return await _refresh_grant(
            refresh_token=refresh_token, client_id=client_id, resource=resource,
            client_secret=client_secret, scope=scope,
        )
    if mcp_oauth.is_legacy_v2_resource(resource, scope):
        raise OAuthServerError("invalid_target", _RETIRED_CONNECTOR)
    if grant_type != "authorization_code":
        raise OAuthServerError(
            "unsupported_grant_type", "supported grants: authorization_code, refresh_token",
        )

    async with database.session_maker() as db:
        pending = (await db.execute(select(OAuthCode.id, OAuthCode.user_id, OAuthCode.resource)
                                    .where(OAuthCode.code == code))).one_or_none() if code else None
        if pending is None:
            raise OAuthServerError("invalid_grant", "unknown or already-redeemed code")
        if mcp_oauth.is_legacy_v2_resource(pending.resource):
            raise OAuthServerError("invalid_target", _RETIRED_CONNECTOR)

        await lock_user(db, pending.user_id)
        row = (await db.execute(delete(OAuthCode).where(
            OAuthCode.id == pending.id, OAuthCode.code == code,
        ).returning(OAuthCode))).scalar_one_or_none()
        if row is None:
            raise OAuthServerError("invalid_grant", "unknown or already-redeemed code")

        try:
            user = await _validate_oauth_code(
                row, db, client_id=client_id, client_secret=client_secret,
                redirect_uri=redirect_uri, code_verifier=code_verifier, resource=resource,
            )
        except OAuthServerError:
            await db.commit()  # A refused exchange consumes the single-use code too.
            raise

        token = mcp_oauth.make_access_token(
            user_id=row.user_id, org_id=row.org_id, scope=row.scope,
            audience=mcp_oauth.normalize_resource(row.resource),  # heal pre-normalization spellings
            token_version=user.token_version, sso_org_id=row.sso_org_id)
        response = {"access_token": token, "token_type": "Bearer",
                    "expires_in": mcp_oauth.ACCESS_TTL_SECONDS, "scope": row.scope}
        if row.client_id != mcp_oauth.VENDOR_CONSOLE_CLIENT_ID:
            response["refresh_token"] = await issue_refresh(
                family_id=_secrets.token_urlsafe(16), client_id=row.client_id, user_id=row.user_id,
                org_id=row.org_id, resource=row.resource, scope=row.scope, db=db, sso_org_id=row.sso_org_id,
            )
        await db.commit()
        return response


async def vendor_console_identity(bearer: str) -> dict | None:
    """Who a vendor console token names: the address, whether it is verified, and every team the
    person may act for there (role included, so the console can require an owner or admin). None
    for any token that is not a live vendor console token."""
    claims = mcp_oauth.read_access_token(
        bearer, expected_audience=mcp_oauth.vendor_console_resource_url()) if bearer else None
    if claims is None:
        return None
    async with database.session_maker() as db:
        user = await db.get(User, claims["sub"])
        if user is None or user.suspended or user.demo or user.token_version != claims["tv"]:
            return None
        rows = (await db.execute(
            select(Membership, Org).join(Org, Org.id == Membership.org_id)
            .where(Membership.user_id == user.id).order_by(Membership.id))).all()
        teams = [{"id": org.id, "slug": org.slug, "name": org.name, "role": m.role}
                 for m, org in rows
                 if not org.suspended and not org.demo
                 and await sso_team_allowed(db, m, claims.get("sso_org_id"))]
        return {"email": user.email, "email_verified": bool(user.email_verified_at), "teams": teams}


async def revoke_oauth_token(token: str) -> None:
    if not token:
        return
    async with database.session_maker() as db:
        matches = OAuthRefresh.token_hash == crypto.hash_token(token)
        user_id = await db.scalar(select(OAuthRefresh.user_id).where(matches))
        if user_id is None:
            return
        await lock_user(db, user_id)
        family_id = await db.scalar(select(OAuthRefresh.family_id).where(matches, OAuthRefresh.user_id == user_id))
        if family_id is not None:
            await revoke_refresh_family(family_id, "revoked by client", db)
            await db.commit()


async def list_oauth_grants(user_id: int) -> list[dict]:
    async with database.session_maker() as db:
        rows = (await db.execute(select(OAuthRefresh).where(
            OAuthRefresh.user_id == user_id, OAuthRefresh.retired_at.is_(None)
        ).order_by(OAuthRefresh.created_at.desc()))).scalars().all()
        seen: set[str] = set()
        out: list[dict] = []
        for row in rows:                      # one entry per GRANT, not per rotation of its token
            if not mcp_oauth.grant_is_manageable(row) or row.family_id in seen:
                continue
            seen.add(row.family_id)
            # Listing and refresh must read the SAME family authority. A token row's org_id is immutable
            # issue provenance and may legitimately name the team used before a later move.
            grant = await db.get(OAuthGrant, row.family_id)
            if grant is None:
                await lock_user(db, user_id)
                grant = await ensure_grant(row.family_id, db)
            org_id = grant.current_org_id if grant is not None else None
            org = await db.get(Org, org_id) if org_id is not None else None
            client = (await db.execute(select(OAuthClient).where(
                OAuthClient.client_id == row.client_id))).scalar_one_or_none()
            out.append({
                "grant": row.family_id,
                "client": (client.client_name if client else "")
                          or _FIRST_PARTY_NAMES.get(row.client_id, row.client_id),
                "team": org.slug if org else None,
                "team_name": org.name if org else None,
                "granted": grant.granted_at.isoformat(timespec="seconds") if grant else None,
            })
        # GET normally reads only, but repairing a family created by an older instance is a durable
        # compatibility backfill. Without this commit the response looks healed once while the
        # inserted authority row is rolled back when the request session closes.
        await db.commit()
        return out


async def move_oauth_grant(*, user_id: int, family_id: str, team: str) -> dict:
    async with database.session_maker() as db:
        await lock_user(db, user_id)
        rows = (await db.execute(select(OAuthRefresh).where(
            OAuthRefresh.family_id == family_id, OAuthRefresh.user_id == user_id,
            OAuthRefresh.retired_at.is_(None)))).scalars().all()
        if not any(mcp_oauth.grant_is_manageable(row) for row in rows):
            raise OAuthGrantError(f"no live grant {family_id!r} on this account")
        org = await resolve_org(team, db)
        member = (await db.execute(select(Membership).where(
            Membership.user_id == user_id, Membership.org_id == org.id))).scalar_one_or_none() if org else None
        # ONE answer for "no such team" and "a team that isn't yours". Told apart, this route reports
        # whether an arbitrary slug exists on treg — a slug-existence oracle any signed-in account could
        # walk. The caller's own teams are already listed to them by `treg org ls`, so the distinction
        # buys them nothing they cannot see elsewhere.
        if org is None or org.suspended or member is None:
            raise OAuthGrantError(
                f"no team {team!r} on this account — see `treg org ls` for the teams you can use",
            )
        # Change only family authority. Token rows are evidence of where each historical bearer was
        # issued and must stay immutable, especially retired rows kept for reuse detection.
        grant = await ensure_grant(family_id, db)
        if grant is None:  # the live-row check above makes this defensive, not a normal outcome
            raise OAuthGrantError(f"no live grant {family_id!r} on this account")
        if not await sso_team_allowed(db, member, grant.sso_org_id):
            raise OAuthGrantError("sign in through this team's SSO before moving this grant")
        grant.current_org_id = org.id
        db.add(grant)
        await db.commit()
        return {
            "grant": family_id, "team": org.slug, "team_name": org.name,
            # Access tokens live an hour and carry the old team until the client refreshes. Saying so
            # is the difference between "it didn't work" and "it hasn't taken effect yet".
            "note": (f"new calls spend from {org.slug!r} once the client refreshes its access token "
                     f"(within {mcp_oauth.ACCESS_TTL_SECONDS // 60} minutes)"),
        }
