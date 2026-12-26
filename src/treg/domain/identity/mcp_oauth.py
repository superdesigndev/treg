"""treg as an OAuth **authorization server** — the metadata, and the tokens it issues.

Everywhere else treg speaks OAuth as a *client*: `oauth.py` builds PKCE challenges to sign in with
GitHub and to connect a provider account. This is the other direction — the thing that mints tokens
rather than the thing that redeems them.

**The `aud` claim is the load-bearing one.** The MCP spec has the client send `resource=<the mcp
url>` on both the authorize and the token request, and the authorization server must copy it into the
token's audience. Without checking it, a token a user granted to *some other* MCP server would work
on ours — the user consented to that server, not to treg, and we would be spending their treg balance
on the strength of it. `read_access_token` therefore takes the expected audience as a REQUIRED
argument. There is no default and no "skip the check" path, because the one thing that must never
happen by accident is not checking.

Not ChatGPT-specific. The MCP authorization spec is the same for every compliant client, so this
serves Claude Code, Cursor and anything else that implements it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import crypto
from ...config import get_settings
from ...models import Membership, OAuthCode, OAuthGrant, OAuthRefresh, Org
from .access import sso_team_allowed

# How long an access token lives. Short, because a refresh token will exist to renew it and a leaked
# access token is only as dangerous as its remaining life.
ACCESS_TTL_SECONDS = 3600

REFRESH_TTL_S = 30 * 24 * 3600   # a connector the user still uses keeps working for a month
ACCOUNT_REVOKED_REASON = "account tokens revoked"
MEMBERSHIP_ENDED_REASON = "membership ended"
ROTATED_REASON = "rotated"

# Hosted Claude can preserve requested scopes while omitting RFC 8707 resource.
DIRECTORY_SCOPE = "treg:directory"
BASE_SCOPES = ["treg:catalog", "treg:call", "treg:read"]


# "treg for Sheets" (the Google Sheets add-on, docs/context/architecture/table.md): a first-party
# public client with its own resource and scope, so its token works only on the `/table` routes and
# an MCP token does not work there. Its token names a DEFAULT team; a request picks one of the
# person's teams with `X-Treg-Org`, checked against membership on every request.
SHEETS_CLIENT_ID = "treg-sheets"
SHEETS_SCOPE = "treg:table"


# "treg for Microsoft 365 Copilot" (treg's declarative agent, docs/context/architecture/mcp-oauth.md):
# a first-party CONFIDENTIAL client of the team MCP. Microsoft's token store sends every plugin's
# code to one shared redirect URI, so that URI cannot tell treg's agent from anyone else's; the
# client secret is what does.
M365_CLIENT_ID = "treg-m365-copilot"
M365_REDIRECT_URI = "https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect"


# The vendor console (a separate service where API vendors apply to be listed): a first-party
# CONFIDENTIAL client that only learns who signed in. Its token has its own resource and scope, is
# accepted only by `GET /vendor-console/me`, and comes without a refresh token, because the console
# reads the identity once and keeps its own session.
VENDOR_CONSOLE_CLIENT_ID = "treg-vendor-console"
VENDOR_CONSOLE_SCOPE = "treg:identity"


def client_secret_matches(client_id: str, presented: str) -> bool | None:
    """None when `client_id` is a public client (PKCE alone binds its code); otherwise whether the
    presented secret is that confidential client's."""
    if client_id == M365_CLIENT_ID:
        expected = get_settings().m365_client_secret
    elif client_id == VENDOR_CONSOLE_CLIENT_ID:
        expected = get_settings().vendor_console_client_secret
    else:
        return None
    return bool(expected) and hmac.compare_digest(presented.encode(), expected.encode())


def vendor_console_resource_url() -> str:
    return get_settings().public_url.rstrip("/") + "/vendor-console"


def is_vendor_console_resource(resource: str) -> bool:
    return bool(resource) and resource.rstrip("/") == vendor_console_resource_url()


def sheets_resource_url() -> str:
    return get_settings().public_url.rstrip("/") + "/table"


def is_sheets_resource(resource: str) -> bool:
    return bool(resource) and resource.rstrip("/") == sheets_resource_url()


CATALOG_SCOPE, CALL_SCOPE, READ_SCOPE = BASE_SCOPES


def granted_mcp_scope(requested: str) -> str:
    """The scope string an MCP grant records: the supported scopes the client asked for, in canonical
    order. A request naming none of the permission scopes (no `scope`, or only names treg does not
    issue) is a request for treg's whole access, which is what MCP clients that omit `scope` expect."""
    asked = set((requested or "").split())
    return " ".join([s for s in BASE_SCOPES if s in asked] or BASE_SCOPES)


def mcp_permissions(scope: str) -> frozenset[str]:
    """The permission scopes an MCP token carries. A grant recorded before scopes were normalized
    may hold an empty or foreign string; it was consented as full access and keeps it."""
    held = frozenset(s for s in (scope or "").split() if s in BASE_SCOPES)
    return held or frozenset(BASE_SCOPES)


# Session cookies and identity tokens share this HMAC construction; the marker keeps them apart.
_TOKEN_TYPE = "treg-mcp-at"


def _key() -> bytes:
    # Same secret as browser sessions, deliberately: one secret to rotate, and rotating it should
    # invalidate every credential at once rather than leaving some class of token still valid.
    from . import session

    return session._key()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mcp_resource_url() -> str:
    """The canonical identifier for the thing being protected — our MCP endpoint.

    Must match what clients send as `resource`, byte for byte, because that string is what ends up in
    the token's audience and what we compare against. The trailing slash is part of it: the transport
    is mounted at `/mcp` and served at `/mcp/`, and a client that resolves the metadata will use the
    form we publish here.
    """
    return urljoin(get_settings().public_url.rstrip("/") + "/", "mcp/")


def mcp_resource_audiences() -> set[str]:
    """Every audience an access token may legitimately carry: the canonical resource URL plus every
    reference-deployment alias. A grant keeps the audience that was consented to for its whole
    lifetime — refresh reissues `row.resource` — so validating against the canonical URL alone
    would 401 every pre-move grant forever, with refresh unable to recover. SYMMETRIC on purpose:
    grants minted on treg.to must equally survive a TREG_PUBLIC_URL rollback to the old name."""
    return {mcp_resource_url(), *(f"https://{h}/mcp/" for h in get_settings().public_host_aliases)}


def is_legacy_v2_resource(resource: str, scope: str = "") -> bool:
    if not resource:
        return DIRECTORY_SCOPE in scope.split()
    return any(resource.rstrip("/") == audience + "v2" for audience in mcp_resource_audiences())


def normalize_resource(resource: str) -> str:
    """Map any slash-variant spelling of OUR OWN resource URLs onto the canonical member of
    `mcp_resource_audiences()`; anything else passes through untouched. Authorization accepts
    `…/mcp` via a forgiving compare, but a token whose audience is stored with that spelling would
    fail the exact audience match forever — so every store/mint/compare site normalizes first."""
    for audience in mcp_resource_audiences():
        if resource.rstrip("/") == audience.rstrip("/"):
            return audience
    return resource


def read_access_token_any(token: str) -> dict | None:
    """`read_access_token` against each legitimate audience — the resource-server-side companion to
    `mcp_resource_audiences()`."""
    for aud in mcp_resource_audiences():
        claims = read_access_token(token, expected_audience=aud)
        if claims is not None:
            return claims
    return None


def protected_resource_metadata() -> dict:
    """`/.well-known/oauth-protected-resource` — "who guards this, and what may you ask for?"."""
    base = get_settings().public_url.rstrip("/")
    return {
        "resource": mcp_resource_url(),
        "authorization_servers": [base],
        "scopes_supported": list(BASE_SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_documentation": f"{base}/llms.txt",
    }


def authorization_server_metadata() -> dict:
    """`/.well-known/oauth-authorization-server` — how to get a token.

    `code` alone: no implicit grant, which OAuth 2.1 drops for good reason. `S256` alone: a client
    offering `plain` is a client whose codes can be replayed. `none` for client auth is correct for
    public clients that use PKCE, which is what every MCP client is.
    """
    base = get_settings().public_url.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(BASE_SCOPES),
        # ChatGPT sends an HTTPS metadata URL as its client_id instead of registering. Advertising
        # this does not replace `registration_endpoint` above — Claude Code and most other clients
        # register dynamically, and supporting only one of the two would lock the others out.
        "client_id_metadata_document_supported": True,
        "service_documentation": f"{base}/llms.txt",
    }


def make_access_token(*, user_id: int, org_id: int, audience: str, scope: str = "",
                      ttl: int = ACCESS_TTL_SECONDS, token_version: int = 0,
                      sso_org_id: int | None = None) -> str:
    """Mint an access token bound to a user, ONE team, and one audience.

    `org_id` is on the token rather than resolved per call on purpose. A person can belong to several
    teams, and the question "which team is this spending from?" must be answered once, by a human, at
    the consent screen — not guessed at request time. It is also what makes a granted token
    revocable in a way the user understands: they granted this client access to that team.
    """
    raw = json.dumps({
        "typ": _TOKEN_TYPE,
        "sub": int(user_id),
        "org": int(org_id),
        "aud": audience,
        "scope": scope,
        "tv": int(token_version),
        "sso_org_id": sso_org_id,
        "exp": int(time.time()) + int(ttl),
    }, separators=(",", ":")).encode()
    sig = hmac.new(_key(), raw, hashlib.sha256).digest()
    return f"{_b64(raw)}.{_b64(sig)}"


def looks_like_access_token(token: str) -> bool:
    """Does this bearer CLAIM to be one of our OAuth access tokens? (No validation — a discriminator.)

    The transport needs to tell "an expired/broken access token" apart from "a per-org token the API
    validates downstream", because the first must be answered `401 error="invalid_token"` (the signal
    that tells an OAuth client to run its refresh grant) while the second must pass through untouched.
    Reading the unverified payload's `typ` is safe for THAT question: a forger gains nothing by making
    an invalid token get the more honest status code."""
    if not token or "." not in token:
        return False
    try:
        return json.loads(_unb64(token.split(".", 1)[0])).get("typ") == _TOKEN_TYPE
    except Exception:  # noqa: BLE001 — not even parseable → not our shape
        return False


def read_access_token(token: str, *, expected_audience: str) -> dict | None:
    """Validate an access token and return its claims, or None.

    `expected_audience` is required and has no default. A token carries the resource its user
    consented to; accepting one addressed elsewhere would let a grant made to another MCP server
    spend a treg balance. Every other check here is ordinary — signature, type, expiry — but this is
    the one that is specific to being a resource server rather than a login system.
    """
    if not token or "." not in token or not expected_audience:
        return None
    try:
        payload, signature = token.split(".", 1)
        raw = _unb64(payload)
        expected_sig = hmac.new(_key(), raw, hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(signature), expected_sig):
            return None
        data = json.loads(raw)
        if data.get("typ") != _TOKEN_TYPE:
            return None                      # a session cookie is not an access token
        if data.get("aud") != expected_audience:
            return None                      # minted for a different resource — not ours to honour
        if int(data.get("exp", 0)) < time.time():
            return None
        return {"sub": int(data["sub"]), "org": int(data["org"]), "aud": data["aud"],
                "scope": data.get("scope", ""), "tv": int(data.get("tv", 0)),
                "exp": int(data["exp"]),
                "sso_org_id": int(data["sso_org_id"]) if data.get("sso_org_id") is not None else None}
    except Exception:  # noqa: BLE001 — a malformed token is simply not a token
        return None


def verify_pkce(verifier: str, challenge: str) -> bool:
    """`S256` only. `plain` is in the spec and is worthless: it makes the challenge equal to the
    secret, so anyone who intercepts the authorization request can redeem the code."""
    if not verifier or not challenge or not verifier.isascii() or not challenge.isascii():
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return hmac.compare_digest(_b64(digest), challenge)


# A client-id metadata document is fetched from a URL the CALLER chose, which makes it a
# request-forgery primitive unless it is fenced. The fence: https only, no redirects followed, a
# public address at connect time, a short timeout, and a size cap. `health` already owns both halves
# of the address check and is reused rather than reimplemented — a second copy of an SSRF guard is a
# second thing to forget to update.
_CIMD_TIMEOUT_S = 5.0
_CIMD_MAX_BYTES = 64 * 1024
CIMD_REFRESH_S = 24 * 3600


def valid_redirect_uri(uri: str) -> bool:
    """A redirect URI must be https, or a loopback http address.

    Loopback is the documented exception and a real need: a CLI client listens on 127.0.0.1 to catch
    the code, and there is no way for it to hold a certificate. Everything else must be https,
    because an authorization code travelling over http is a code an eavesdropper can redeem.
    """
    from urllib.parse import urlsplit

    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    if not u.hostname or u.fragment:      # a fragment cannot be matched exactly and hides intent
        return False
    if u.scheme == "https":
        return True
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "::1", "localhost")


def redirect_uri_allowed(client, uri: str) -> bool:
    """EXACT match against what the client registered — with ONE spec-mandated exception for loopback.

    Not a prefix or a host comparison. Prefix matching is the classic way this check is defeated —
    `https://good.example.com.evil.test/` starts with the registered origin, and an open redirect
    under a registered host turns one sloppy page into stolen authorization codes.

    The exception, per **RFC 8252 §7.3**: a native/CLI client (Claude Code, Codex, Cursor) listens on
    a loopback port it cannot know in advance, so it registers a PORTLESS loopback URI
    (`http://localhost/callback`) and sends the actual ephemeral port at authorize time
    (`http://localhost:52713/callback`). The AS **MUST** allow the port to vary. So for a loopback
    request we match scheme + host + path and IGNORE the port. This is safe where the public-host case
    is not: the redirect lands on the USER'S OWN machine, so there is no remote party to steal the code
    — the open-redirect attack the exact-match defends against does not exist on 127.0.0.1.
    """
    if not uri:
        return False
    registered = client.redirect_uris or []
    if uri in registered:
        return True
    from urllib.parse import urlsplit

    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    loopback = {"127.0.0.1", "::1", "localhost"}
    if u.scheme != "http" or u.hostname not in loopback:
        return False        # only loopback http gets the port-flexible path; everything else is exact
    for r in registered:
        try:
            ru = urlsplit(r)
        except ValueError:
            continue
        if ru.scheme == "http" and ru.hostname in loopback \
                and ru.hostname == u.hostname and (ru.path or "/") == (u.path or "/"):
            return True     # same loopback host + path, any port — RFC 8252 §7.3
    return False


async def fetch_client_id_metadata(url: str) -> dict | None:
    """Fetch a client-id metadata document, or None if it is not safe or not usable.

    Returning None rather than raising: an unreachable or malformed document is a client we cannot
    identify, which is a refusal, not a server error.
    """
    from urllib.parse import urlsplit

    import httpx

    from . import health

    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        return None
    if not health.safe_webhook_url(url):
        return None
    try:
        if not await health.host_is_public_async(u.hostname, health.host_is_public):
            return None
    except health.AddressLookupTimedOut:
        return None
    try:
        async with httpx.AsyncClient(timeout=_CIMD_TIMEOUT_S, follow_redirects=False, trust_env=False,
                                     transport=health.pinned_transport(always=True, trust_env=False)) as c:
            r = await c.get(url, headers={"Accept": "application/json"})
        if r.status_code != 200 or len(r.content) > _CIMD_MAX_BYTES:
            return None
        doc = r.json()
    except Exception:  # noqa: BLE001 — any failure to fetch is "cannot identify this client"
        return None
    if not isinstance(doc, dict):
        return None
    # The document must claim the URL it was served from. Without this, a document hosted anywhere
    # could assert someone else's client_id and inherit their consent.
    if doc.get("client_id") not in (None, url):
        return None
    redirects = [r for r in (doc.get("redirect_uris") or []) if isinstance(r, str)]
    redirects = [r for r in redirects if valid_redirect_uri(r)]
    if not redirects:
        return None
    return {
        "client_id": url,
        "client_name": str(doc.get("client_name") or url)[:200],
        "client_uri": str(doc.get("client_uri") or "")[:500],
        "logo_uri": str(doc.get("logo_uri") or "")[:500],
        "redirect_uris": redirects[:20],
        "scope": str(doc.get("scope") or "")[:200],
    }


def new_client_id() -> str:
    """Opaque, for dynamically registered clients. Not guessable, and not carrying meaning: a
    client_id that encoded anything would tempt something downstream into parsing it."""
    import secrets

    return "treg-client-" + secrets.token_urlsafe(24)


async def ensure_grant(family_id: str, db: AsyncSession) -> OAuthGrant | None:
    """Return this family's authority row, reconstructing a rolling-deploy gap if necessary.

    A35 backfilled every family that existed when a new instance started, but a rolling deploy runs
    old and new binaries together. An old instance can therefore issue another OAuthRefresh AFTER
    the one-time backfill, without the OAuthGrant row it knows nothing about. Listing then showed a
    null team, team moves answered 404, and the first rotation made the grant look newly consented.

    The oldest refresh row is the only surviving consent-time authority for such a family. The raw
    upsert is intentional: both supported databases implement this spelling, and ON CONFLICT makes
    two new instances repairing the same old-binary write converge instead of racing into a unique
    constraint failure.
    """
    grant = await db.get(OAuthGrant, family_id)
    if grant is not None:
        return grant
    oldest = (await db.execute(select(OAuthRefresh).where(
        OAuthRefresh.family_id == family_id
    ).order_by(OAuthRefresh.created_at, OAuthRefresh.id).limit(1))).scalars().first()
    if oldest is None:
        return None
    await db.execute(text(
        "INSERT INTO oauthgrant (family_id, current_org_id, granted_at) "
        "VALUES (:family_id, :org_id, :granted_at) "
        "ON CONFLICT (family_id) DO NOTHING"
    ), {"family_id": family_id, "org_id": oldest.org_id, "granted_at": oldest.created_at})
    return await db.get(OAuthGrant, family_id)


async def family_org(family_id: str, db: AsyncSession) -> int | None:
    """Which team future tokens in this grant family spend from.

    Mutable family authority has its own row. Token rows retain the team each token was issued under
    so a later replay audit keeps its original attribution. The previous oldest-token authority made
    moves stick across refresh races, but only by rewriting retired history.

    The residual window is the one no design without distributed locking removes: an access token
    already minted for the old team keeps working until it expires (≤ ACCESS_TTL_SECONDS). The
    FAMILY, though, converges on the move — the next rotation reads this row and mints for the new
    team — so the move is never undone, only briefly overlapped.
    """
    grant = await ensure_grant(family_id, db)
    return grant.current_org_id if grant is not None else None


def refresh_is_live(row: OAuthRefresh, *, now: datetime | None = None) -> bool:
    """Check the refresh token's lifetime, independently of its resource."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    return row.retired_at is None and row.expires_at >= now


def grant_is_manageable(row: OAuthRefresh) -> bool:
    return refresh_is_live(row) and not is_legacy_v2_resource(row.resource, row.scope)


async def has_live_grant(user_id: int, org_id: int, db: AsyncSession) -> bool:
    """Has this user exchanged a code for a live MCP grant currently assigned to this team?"""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    audiences = mcp_resource_audiences()
    live = (select(OAuthRefresh.id)
            .join(OAuthGrant, OAuthGrant.family_id == OAuthRefresh.family_id)
            .where(OAuthGrant.current_org_id == org_id, OAuthRefresh.user_id == user_id,
                   OAuthRefresh.retired_at.is_(None), OAuthRefresh.expires_at >= now,
                   OAuthRefresh.resource.in_(audiences | {a.rstrip("/") for a in audiences})))
    return (await db.execute(select(live.exists()))).scalar_one()


async def issue_refresh(*, family_id: str, client_id: str, user_id: int, org_id: int,
                         resource: str, scope: str, db: AsyncSession,
                         sso_org_id: int | None = None) -> str:
    """Mint a refresh token and store only its hash — a database copy is a database leak."""
    import secrets as _s

    if await db.get(OAuthGrant, family_id) is None:
        db.add(OAuthGrant(family_id=family_id, current_org_id=org_id,
                          sso_org_id=sso_org_id))
    token = _s.token_urlsafe(40)
    db.add(OAuthRefresh(
        token_hash=crypto.hash_token(token), family_id=family_id, client_id=client_id,
        user_id=user_id, org_id=org_id, resource=resource, scope=scope,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
        + timedelta(seconds=REFRESH_TTL_S)))
    return token


async def move_sheets_default(db: AsyncSession, user_id: int, grant: OAuthGrant) -> Membership | None:
    """Move a Sheets grant off its former default to the first team this sign-in may use."""
    if grant.sso_org_id == grant.current_org_id:
        return None
    candidates = await db.scalars(select(Membership).join(Org, Org.id == Membership.org_id).where(
        Membership.user_id == user_id, Membership.org_id != grant.current_org_id,
        Org.suspended.is_(False),
    ).order_by(Membership.id))
    for candidate in candidates:
        if await sso_team_allowed(db, candidate, grant.sso_org_id):
            grant.current_org_id = candidate.org_id
            return candidate
    return None


async def retire_membership_grants(db: AsyncSession, user_id: int, org_id: int) -> None:
    """End this membership's consent under the user lock, preserving rotation history."""
    await db.execute(delete(OAuthCode).where(OAuthCode.user_id == user_id, OAuthCode.org_id == org_id))
    families = await db.execute(
        select(OAuthRefresh.family_id, OAuthRefresh.resource, OAuthGrant)
        .outerjoin(OAuthGrant, OAuthGrant.family_id == OAuthRefresh.family_id)
        .where(OAuthRefresh.user_id == user_id, OAuthRefresh.retired_at.is_(None),
               (OAuthGrant.current_org_id == org_id) | OAuthGrant.family_id.is_(None))
        .distinct().execution_options(populate_existing=True)
    )
    retire = []
    for family_id, resource, grant in families:
        grant = grant or await ensure_grant(family_id, db)
        if grant is None or grant.current_org_id != org_id:
            continue
        if is_sheets_resource(resource) and await move_sheets_default(db, user_id, grant):
            continue
        retire.append(family_id)
    if retire:
        await db.execute(update(OAuthRefresh).where(
            OAuthRefresh.user_id == user_id, OAuthRefresh.family_id.in_(retire),
            OAuthRefresh.retired_at.is_(None),
        ).values(retired_at=datetime.now(timezone.utc).replace(tzinfo=None),
                 retired_reason=MEMBERSHIP_ENDED_REASON))


async def revoke_user_grants(user_id: int, db: AsyncSession) -> None:
    """End pending and active grants across all resources under the caller's user lock."""
    await db.execute(delete(OAuthCode).where(OAuthCode.user_id == user_id)
                     .execution_options(synchronize_session=False))
    await db.execute(update(OAuthRefresh).where(
        OAuthRefresh.user_id == user_id, OAuthRefresh.retired_at.is_(None),
    ).values(retired_at=datetime.now(timezone.utc).replace(tzinfo=None),
             retired_reason=ACCOUNT_REVOKED_REASON).execution_options(synchronize_session=False))


async def revoke_refresh_family(family_id: str, reason: str, db: AsyncSession) -> int:
    """Retire the remaining refresh tokens in one grant family."""
    rows = (await db.execute(select(OAuthRefresh).where(
        OAuthRefresh.family_id == family_id, OAuthRefresh.retired_at.is_(None)))).scalars().all()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for r in rows:
        r.retired_at, r.retired_reason = now, reason
        db.add(r)
    return len(rows)
