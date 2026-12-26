"""Caller identity, token, role, and authorization resolution."""

from __future__ import annotations

import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto

from fastapi import Cookie, Depends, Header, HTTPException, Request
from sqlalchemy import exists, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import crypto
from ...config import get_settings
from ...infra.db import get_session
from ...models import ROLE_RANK, ApiKey, EnterpriseSSO, Ephemeral, Membership, Org, User
from . import api_keys as managed_keys
from .emails import (
    PUBLIC_DEMO_DOMAIN,
    SANDBOX_DOMAIN,
    is_machine_email,
    norm_email,
)
from . import session as sess


async def lock_user(db: AsyncSession, user_id: int) -> None:
    """Serialize identity-scoped mutations until the caller commits or rolls back.

    A no-op UPDATE takes a row lock on Postgres and a write lock on SQLite, where
    SELECT FOR UPDATE is ignored. Identity fields and token validity stay unchanged.
    """
    await db.execute(update(User).where(User.id == user_id).values(id=User.id)
                     .execution_options(synchronize_session=False))


class Credential(Enum):
    SESSION = auto()
    DEFAULT = auto()
    ORG_LESS = auto()
    TEAM_HASH = auto()
    BOOTSTRAP = auto()
    OAUTH_BRIDGE = auto()
    INTERNAL = auto()

    @property
    def is_person(self) -> bool:
        return self in (Credential.SESSION, Credential.DEFAULT, Credential.ORG_LESS)


@dataclass(frozen=True)
class Identity:
    user: User
    credential: Credential
    sso_org_id: int | None = None
    membership: Membership | None = None
    api_key: ApiKey | None = None
    org: Org | None = None

    @property
    def is_person(self) -> bool:
        return self.credential.is_person and not is_machine_email(self.user.email)

    @property
    def bootstrap(self) -> bool:
        return self.credential is Credential.BOOTSTRAP


@dataclass
class Caller:
    """The resolved caller: their membership (org + role + token), identity, and org row.
    A token identifies a (user, org) pair, so `org_id`/`email`/`role` all come from here.
    """

    membership: Membership
    user: User
    org: Org
    api_key: ApiKey | None
    credential: Credential = Credential.INTERNAL
    sso_org_id: int | None = None

    @property
    def is_person(self) -> bool:
        return self.credential.is_person and not is_machine_email(self.email)

    @property
    def org_id(self) -> int:
        return self.membership.org_id

    @property
    def email(self) -> str:
        return self.user.email

    @property
    def role(self) -> str:
        return self.membership.role


async def _read_token(
    token: str, db: AsyncSession,
) -> tuple[Membership | None, ApiKey | None, User | None]:
    """The rows a team token names, each read once: its membership, managed key and user."""
    if not token:
        return None, None, None
    token_hash = crypto.hash_token(token)
    key = (await db.execute(select(ApiKey).where(ApiKey.key_hash == token_hash))).scalar_one_or_none()
    if key is not None:
        # A known managed record always wins. Never continue to Membership.token_hash after a
        # disable or revoke, because that would make the compatibility column a revoke bypass.
        if key.state == managed_keys.DISABLED:
            raise HTTPException(status_code=401, detail="disabled key")
        if key.state == managed_keys.REVOKED:
            raise HTTPException(status_code=401, detail="revoked key")
        membership = await db.get(Membership, key.membership_id) if key.membership_id else None
        if membership is None:
            raise HTTPException(status_code=403, detail="membership removed or suspended")
    else:
        membership = (
            await db.execute(select(Membership).where(Membership.token_hash == token_hash))
        ).scalar_one_or_none()
    if membership is None:
        return None, None, None
    user = await db.get(User, membership.user_id)
    _refuse_sandbox_visitor(user)
    return membership, key, user


async def membership_by_token(token: str, db: AsyncSession) -> Membership | None:
    return (await _read_token(token, db))[0]


async def user_from_session(cookie: str, db: AsyncSession) -> User | None:
    return await _session_user(sess.read_session_claims(cookie), db)


async def _session_user(claims: dict | None, db: AsyncSession) -> User | None:
    if claims is None:
        return None
    jti = claims.get("jti")
    if jti:
        signed_out = exists().where(Ephemeral.ns == sess.REVOKED_SESSION_NS, Ephemeral.k == jti)
        row = (await db.execute(select(User, signed_out).where(User.id == claims["uid"]))).first()
        if row is None or row[1]:
            return None
        user = row[0]
    else:
        user = await db.get(User, claims["uid"])
    if user is None or user.suspended or claims["tv"] != user.token_version:  # revoked = tv mismatch
        return None
    _refuse_sandbox_visitor(user)
    return user


async def org_by_slug(ref: str, db: AsyncSession) -> Org | None:
    """A signed team reference is a slug, including when it consists entirely of digits."""
    if not ref:
        return None
    org = (await db.execute(select(Org).where(Org.slug == ref))).scalar_one_or_none()
    if org is not None:
        return org
    return (await db.execute(select(Org).where(Org.previous_slug == ref))).scalar_one_or_none()


async def resolve_org(ref: str, db: AsyncSession) -> Org | None:
    """X-Treg-Org also accepts a numeric id, after current and previous slugs."""
    org = await org_by_slug(ref, db)
    if org is not None:
        return org
    # int() of a huge all-digit ref would overflow SQLite's 64-bit INTEGER → 500 inside the auth
    # dependency; bound it so an out-of-range X-Treg-Org just falls through to the 400.
    return await db.get(Org, int(ref)) if (ref.isdigit() and int(ref) < 2**63) else None


class TeamSSORequired(Exception):
    """A valid credential lacks the SSO proof required by its team."""


async def sso_team_allowed(db: AsyncSession, membership: Membership,
                           sso_org_id: int | None) -> bool:
    """Whether this human sign-in may act for a team, including its SSO scope."""
    if sso_org_id is not None and sso_org_id != membership.org_id:
        return False
    enterprise = await db.get(EnterpriseSSO, membership.org_id)
    return not (enterprise is not None and enterprise.enforced
                and membership.role != "owner" and sso_org_id != membership.org_id)


async def require_team_admin(db: AsyncSession, user_id: int, org_id: int, sso_org_id: int | None) -> None:
    """Check a team selected by path for a signed-in person."""
    membership = await db.scalar(select(Membership).where(
        Membership.user_id == user_id, Membership.org_id == org_id,
    ))
    if membership is None or not role_at_least(membership.role, "admin"):
        raise HTTPException(403, "owner or admin role in this team is required")
    if not await sso_team_allowed(db, membership, sso_org_id):
        raise HTTPException(403, "sign in through this team's SSO")
    org = await db.get(Org, org_id)
    if org is None or org.suspended:
        raise HTTPException(403, "org suspended")


async def _membership_default(db: AsyncSession, user: User, org: Org) -> tuple[Membership, ApiKey] | None:
    row = (await db.execute(select(Membership, ApiKey).join(
        ApiKey, ApiKey.membership_id == Membership.id,
    ).where(
        Membership.user_id == user.id, Membership.org_id == org.id,
        ApiKey.org_id == org.id, ApiKey.kind == managed_keys.DEFAULT_KIND,
    ))).one_or_none()
    if row is None:
        return None
    membership, key = row
    if key.state == managed_keys.DISABLED:
        raise HTTPException(401, "disabled key")
    if key.state != managed_keys.ACTIVE:
        raise HTTPException(401, "revoked key")
    return membership, key


async def live_default_key(claims: dict, user: User, db: AsyncSession) -> Identity:
    """Validate the issuing membership independently of any requested destination team."""
    org = await org_by_slug(claims["org"], db)
    pair = await _membership_default(db, user, org) if org else None
    if pair is None:
        raise HTTPException(401, "revoked key")
    membership, key = pair
    if claims.get("kg", 0) != key.default_generation:
        raise HTTPException(401, "revoked key")
    return Identity(user, Credential.DEFAULT, claims.get("sso_org_id"), membership, key, org)


async def read_credential(token: str, cookie: str, db: AsyncSession, *, org_ref: str = "") -> Identity | None:
    """Resolve one credential without provisioning keys or choosing a destination team."""
    if not token:
        claims = sess.read_session_claims(cookie)
        user = await _session_user(claims, db)
        if user is None:
            return None
        return Identity(user, Credential.SESSION, claims.get("sso_org_id"))
    membership, key, user = await _read_token(token, db)
    if membership is not None:
        if user is None:
            return None
        return Identity(user, Credential.TEAM_HASH, key.sso_org_id if key else None, membership, key)
    claims = sess.read_identity_claims(token)
    if claims is None:
        return None
    user = await db.get(User, claims["uid"])
    if user is None or claims["tv"] != user.token_version:
        return None
    _refuse_sandbox_visitor(user)
    if sess.is_default_key(claims):
        return await live_default_key(claims, user, db)
    if claims.get("scope") == sess.BOOTSTRAP_SCOPE:
        kind = Credential.BOOTSTRAP
    elif sess.is_oauth_bridge(claims):
        kind = Credential.OAUTH_BRIDGE
    else:
        # An unpinned identity observes disablement in the selected team but has no generation.
        kind = Credential.ORG_LESS
        org = await resolve_org(org_ref, db)
        if org and (pair := await _membership_default(db, user, org)):
            return Identity(user, kind, claims.get("sso_org_id"), *pair, org=org)
    return Identity(user, kind, claims.get("sso_org_id"))


async def optional_credential(token: str, cookie: str, db: AsyncSession) -> Identity | None:
    """Resolve a credential for attribution, treating refused tokens as anonymous."""
    try:
        return await read_credential(token, cookie, db)
    except HTTPException:
        return None


async def identify(
    x_treg_token: str, x_treg_org: str, treg_session: str, db: AsyncSession, *,
    scope_allows: Callable[[int], bool],
) -> Identity:
    """Account entry, including the limited team list available to a human team key."""
    identity = await read_credential(x_treg_token, treg_session, db, org_ref=x_treg_org)
    if identity is None or identity.user.suspended:
        raise HTTPException(401, "invalid token" if x_treg_token else "not authenticated")
    if is_machine_email(identity.user.email) or (
        identity.api_key is not None and identity.api_key.kind == managed_keys.AGENT_KIND
    ):
        raise HTTPException(403, "this token belongs to a machine identity and cannot act as a user")
    if identity.sso_org_id is not None and not scope_allows(identity.sso_org_id):
        raise HTTPException(403, "sign in normally for account-wide actions")
    # Return the pool slot before an application handler opens another session.
    await db.commit()
    return identity


async def _account(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> Identity:
    # For a CLI exchange the header selects the destination, never the issuing key.
    if request.url.path == "/auth/cli-token":
        x_treg_org = ""
    identity = await identify(x_treg_token, x_treg_org, treg_session, db,
                              scope_allows=lambda org_id: _sso_scope_allows(request, org_id))
    request.state.sso_org_id = identity.sso_org_id
    return identity


async def require_identity(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> Identity:
    identity = await _account(request, x_treg_token, x_treg_org, treg_session, db)
    managed_keys.touch(managed_keys.last_used_snapshot(identity.api_key))
    return identity


_PERSON_REQUIRED = "sign in with `treg login` or the dashboard to act for your account"


async def require_person(identity: Identity = Depends(_account)) -> User:
    if not identity.is_person:
        raise HTTPException(403, _PERSON_REQUIRED)
    managed_keys.touch(managed_keys.last_used_snapshot(identity.api_key))
    return identity.user


async def require_onboarding(identity: Identity = Depends(_account)) -> User:
    if not identity.bootstrap:
        return await require_person(identity)
    return identity.user


async def require_no_memberships(db: AsyncSession, user_id: int) -> None:
    if await db.scalar(select(exists().where(Membership.user_id == user_id))):
        raise HTTPException(403, "team setup is complete - " + _PERSON_REQUIRED)


async def lock_first_team(db: AsyncSession, user_id: int) -> None:
    await lock_user(db, user_id)
    await require_no_memberships(db, user_id)


async def require_team_joiner(
    identity: Identity = Depends(_account), db: AsyncSession = Depends(get_session),
) -> Identity:
    if identity.bootstrap:
        await require_no_memberships(db, identity.user.id)
        await db.commit()
    else:
        await require_person(identity)
    return identity


def _sso_scope_allows(request: Request, org_id: int) -> bool:
    path = request.url.path.split("/")
    scoped_team_path = len(path) > 2 and path[1] == "orgs" and path[2] == str(org_id)
    scoped_entry = request.url.path == "/orgs" and request.method == "GET"
    scoped_key = request.url.path == "/auth/cli-token"
    account_kill_switch = request.url.path == "/auth/revoke-tokens" and request.method == "POST"
    return scoped_team_path or scoped_entry or scoped_key or account_kill_switch


class NoTeam(HTTPException):
    """A refusal that means the identity is fine and only the team is missing: none chosen, one the
    user has left, or the bootstrap token before team setup. Callers that can answer without a team
    (bare `treg`, `GET /home`) catch this type; every other refusal stays a refusal."""


NOT_A_MEMBER = "not a member of this org"
TEAM_SETUP_PENDING = "this temporary login token cannot access team resources - run `treg login` and pick or create a team"


async def require_member(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> Caller:
    caller = await resolve_member(x_treg_token, x_treg_org, treg_session, db)
    if caller.credential is Credential.TEAM_HASH and caller.api_key is None:
        caller.api_key = await managed_keys.register_membership_token(
            db, caller.membership, caller.user, x_treg_token, provision_default=False,
        )
    usage = managed_keys.last_used_snapshot(caller.api_key)
    await db.commit()
    managed_keys.touch(usage)
    return caller


async def resolve_member(
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> Caller:
    """Read a team membership without registering a legacy hash or recording usage."""
    identity = await read_credential(x_treg_token, treg_session, db, org_ref=x_treg_org)
    if identity is None:
        raise HTTPException(401, "invalid token" if x_treg_token else "not authenticated")
    user, membership, api_key = identity.user, identity.membership, identity.api_key
    if user.suspended:
        raise HTTPException(403, "account suspended")
    if identity.bootstrap:
        raise NoTeam(403, TEAM_SETUP_PENDING)
    if identity.credential is Credential.TEAM_HASH:
        org = await db.get(Org, membership.org_id)
        if org is None:
            raise HTTPException(401, "invalid token")
    elif identity.org is not None:
        org = identity.org
        if identity.credential is Credential.DEFAULT and x_treg_org and x_treg_org != org.slug:
            requested = await resolve_org(x_treg_org, db)
            if requested is None or requested.id != org.id:
                raise HTTPException(403, (
                    "this key belongs to another team — use this team's Default key; "
                    "if you use the treg CLI, run `treg update`, then `treg login`"
                ))
    else:
        org = await resolve_org(x_treg_org, db)
        if org is None:
            raise NoTeam(400, "choose an org (send X-Treg-Org)")
        membership = (await db.execute(select(Membership).where(
            Membership.user_id == user.id, Membership.org_id == org.id,
        ))).scalar_one_or_none()
        if membership is None:
            raise NoTeam(403, NOT_A_MEMBER)
    if org.suspended:
        raise HTTPException(403, "org suspended")
    if identity.sso_org_id is not None and identity.sso_org_id != org.id:
        raise HTTPException(403, "this key belongs to another team" if x_treg_token
                            else "sign in separately for this team")
    if not await sso_team_allowed(db, membership, identity.sso_org_id):
        raise HTTPException(403, "sign in through this team's SSO")
    return Caller(membership, user, org, api_key, identity.credential, sso_org_id=identity.sso_org_id)


_STAFF_ACTOR = re.compile(r"[^@\s]{1,64}@[^@\s]{1,120}|[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def staff_actor(named: str | None) -> str:
    """Who acted, as the operator console names them: a person's email or a machine's name."""
    if named and _STAFF_ACTOR.fullmatch(named):
        return f"admin:{named}"
    return "admin"


async def require_superadmin(x_treg_token: str = Header(default="")) -> str:
    """Cross-tenant gate for /admin/*: the env admin token, held by the operator's own console, and
    nothing else. Returns the principal recorded for audit."""
    if not x_treg_token:
        raise HTTPException(status_code=401, detail="not authenticated")
    admin = get_settings().admin_token
    if not (admin and hmac.compare_digest(x_treg_token, admin)):
        raise HTTPException(status_code=403, detail="super-admin required")
    return "env-admin"


def role_at_least(role: str, minimum: str) -> bool:
    return ROLE_RANK.get(role, -1) >= ROLE_RANK.get(minimum, 99)


def can_manage(caller: Caller, resource) -> bool:
    """Admin/owner may manage any resource in the org; a member only what they created."""
    return role_at_least(caller.role, "admin") or resource.owner == caller.email


def require_can_register(caller: Caller) -> None:
    """Registering (secrets/tools/skills/oauth) needs member+. A viewer may only call + read."""
    if not role_at_least(caller.role, "member"):
        raise HTTPException(status_code=403, detail="viewers can call and read, but cannot register")


SANDBOX_CLOSED = "the demo sandbox is closed — sign in at treg.to to use treg"


PUBLIC_DEMO_CLOSED = "public demo tokens are closed - use a team API key"


def _refuse_sandbox_visitor(user: User | None) -> None:
    if user is None:
        return
    email = norm_email(user.email)
    if email.endswith(f"@{SANDBOX_DOMAIN}"):
        raise HTTPException(status_code=403, detail=SANDBOX_CLOSED)
    if email.endswith(f"@{PUBLIC_DEMO_DOMAIN}"):
        raise HTTPException(status_code=403, detail=PUBLIC_DEMO_CLOSED)


# Entirely configuration: `TREG_BLOCKED_EMAIL_DOMAINS` and nothing else. An unset variable blocks
# nothing, which is the default. Two rules:
#   - match the DOMAIN only, never the whole address. Matching the address false-flags real people
#     whose USERNAME happens to contain a listed string.
#   - walk parent domains, whole labels off the front only and never the bare last label, because
#     registering `<random>.<listed-domain>` is otherwise a one-line bypass. The walk is safe
#     because no entry can be a bare public suffix: `config._blocked_email_domains` drops dotless
#     entries, so a typed `com` cannot refuse the world.
# A PURE classifier: refusing, logging and skipping a perk are the caller's decisions
# (`application.signup.blocked_email`).
#
# There is deliberately no list in the code. A blocklist is a speed bump — a new domain costs the
# other side minutes — so its only value is being editable in the same minutes, which a deploy is
# not.


def email_domain(email: str) -> str:
    """The lowercased domain part of an address, "" when there is none. The ONLY part of an address
    the blocklist ever looks at."""
    return norm_email(email).rpartition("@")[2]


def is_blocked_email(email: str) -> bool:
    """Pure classifier: is this address on a configured domain, or on a subdomain of one? An unset
    `TREG_BLOCKED_EMAIL_DOMAINS` blocks nothing."""
    blocked = get_settings().blocked_email_domain_set
    if not blocked:
        return False
    domain = email_domain(email)
    if not domain:
        return False
    labels = domain.split(".")
    for i in range(len(labels) - 1):  # every parent domain, never the bare last label
        if ".".join(labels[i:]) in blocked:
            return True
    return False
