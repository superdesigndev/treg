"""The API — the only brain. CLI + skill are thin clients over this.

Surface: open user registration (creates a personal org) + per-membership token auth; full CRUD
on secrets and tools; the /skills composer (register a whole skill = bundle + its secrets + its
tool(s) atomically) and /bundles reads; the /call proxy with a fire-and-forget audit record; and
/calls. A tool carries a LIST of bindings (multi-credential), with flat single-binding sugar on POST.

Multi-tenancy: a token = a (user, org) Membership. Every list/create/mutation and the proxy are
scoped to the caller's org; `owner` (creator email) drives the member-vs-admin role gate.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import cast

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute, defer
from sqlmodel import select

from . import archive, audit, crypto, localrun, oauth_providers, ratestore
from .application import asynctasks as async_task_app
from .application import catalog_search as search_app
from .application import end_users as end_user_app
from .application.call import service as call_service
from .application.call import suppression as call_suppression
from .application.call.resolve import END_USER_HEADER
from .caller_metadata import _client_of
from .config import get_settings
from .domain import asynctasks
from .domain.catalog import store as catalog_store
from .domain.connections.team_secrets import get_team_secret
from .infra import team_guard
from .infra.db import get_report_session, get_session, session_maker
from .domain.governance.access import pinned_tag_predicates
from .domain.governance.teams import _unique_slug
from .domain.identity.access import (
    Caller,
    _membership_by_token,
    _resolve_org,
    _require_can_register,
    _role_at_least,
    _user_from_identity_token,
    _user_from_session,
    require_member,
)
from .domain.identity import api_keys as managed_keys
from .domain.identity import session as identity_session
from .models import (
    AsyncTaskRecord, CallCharge, CallRecord, CapabilityPin, LedgerEntry, Membership, Org,
    RunRecord, Tool, ToolRequest, User,
)
from .routers import activity as activity_routes
from .routers.responses import activity as activity_responses
from .routers.responses import local_runs as local_run_responses
from .routers.responses import meta as meta_responses
from .routers import admin as admin_routes
from .routers import api_keys as api_key_routes

from .routers import arena as arena_routes
from .routers import web_arena as web_arena_routes
from .routers import rankings as rankings_routes
from .routers import compare as compare_routes
from .routers import showcase as showcase_routes
from .routers import suppression as suppression_routes
from .routers import images as images_routes
from .routers import auth as auth_routes
from .routers import billing as billing_routes
from .routers import call as call_routes
from .routers import catalog as catalog_routes
from .routers import connections as connection_routes
from .routers import enterprise_sso as enterprise_sso_routes
from .routers import cli_client as cli_client_routes
from .routers import feedback as feedback_routes
from .routers import hub as hub_routes
from .routers import media as media_routes
from .routers import onboard as onboard_routes
from .routers import orgs as org_routes
from .routers import provider_resources as provider_resource_routes
from .routers import referrals as referral_routes
from .routers import resources as resources_routes
from .routers import table as table_routes
from .routers import tasks as task_routes
from .routers import view as view_routes
from .routers import lifecycle_email as lifecycle_email_routes
from .routers import web as web_routes
from .routers.auth import _client_ip
from .routers.auth_helpers import _same_origin
from .routers.call import _enforce_daily_cap, _require_tool_use_http
from .routers.orgs import _day_start_utc, _enforce_deny, _require_admin_of
from .routers.web import LOCAL_USER_EMAIL, _WEB_DIR
from .timeutil import utcnow_naive as _utcnow_naive

# _mount_static reads these directories off `api_module`.
from .routers.web import _LOGO_DIR, _MEDIA_DIR, _TOUR_DIR, _VENDOR_DIR  # noqa: F401


LOCAL_ORG_NAME = "personal"


async def _bootstrap_single_user() -> None:
    """Frictionless local mode: make the machine's owner exist, so `curl … | sh` lands on a dashboard
    that is already signed in — no account, no email, no password.

    Idempotent, and the token is STABLE across restarts (rotating it every boot would break the CLI
    config the installer just wrote). It is re-minted only when the token file is missing, i.e. the
    user deleted it and needs a new one. Gated by `single_user_ok`, which refuses anything that isn't
    a local sqlite box — see config.Settings.
    """
    s = get_settings()
    if not s.single_user_ok:
        return
    path = Path(s.single_user_token_file).expanduser()
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == LOCAL_USER_EMAIL))).scalar_one_or_none()
        if user is None:
            user = User(email=LOCAL_USER_EMAIL, onboarded=True)
            db.add(user)
            await db.flush()
        # Adopt an org ONLY through a membership this identity already has. Looking one up by the
        # slug `personal` and joining it as owner would, on a database that is not fresh, hand the
        # password-less local identity ownership of a team that belongs to someone else — and an
        # owner is exempt from every ACL. A new team therefore takes a FREE slug (`personal-2`, …)
        # rather than colliding with whatever already holds `personal`.
        membership = (await db.execute(
            select(Membership).where(Membership.user_id == user.id).order_by(Membership.id)
        )).scalars().first()
        token = ""
        if membership is None:
            org = Org(name=LOCAL_ORG_NAME.title(), slug=await _unique_slug(LOCAL_ORG_NAME, db))
            db.add(org)
            await db.flush()
            token = crypto.new_token()
            membership = Membership(user_id=user.id, org_id=org.id, role="owner",
                                    token_hash=crypto.hash_token(token))
            db.add(membership)
            await db.flush()
            await managed_keys.register_membership_token(db, membership, user, token)
        else:
            org = await db.get(Org, membership.org_id)
            if not path.exists():
                token = crypto.new_token()
                await managed_keys.replace_membership_token(
                    db, membership, user, token, actor_email=user.email,
                    name="Local installation key",
                )
        team = org.slug if org is not None else LOCAL_ORG_NAME
        await db.commit()
    if token:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token)
        path.chmod(0o600)
    shown = token or "(unchanged — see " + str(path) + ")"
    print(f"\n  treg is ready — no account needed."
          f"\n  Dashboard  {s.public_url}/app"
          f"\n  Team       {team}"
          f"\n  Token      {shown}\n", flush=True)


router = APIRouter()
app = router  # temporary decorator target; replaced by the compatibility FastAPI app at EOF


async def _id_out_of_range(request: Request, exc: OverflowError) -> JSONResponse:
    # A huge all-digit path param (e.g. /secrets/999…) overflows SQLite's 64-bit INTEGER at bind
    # time; that's a non-existent id, not a server fault — surface a 404 instead of a 500.
    return JSONResponse({"detail": "identifier out of range"}, status_code=404)


async def _db_id_out_of_range(request: Request, exc: DBAPIError) -> JSONResponse:
    # asyncpg refuses a parameter past Postgres's 32-bit `integer` while binding it, and SQLAlchemy
    # wraps that OverflowError in a DBAPIError. Any other database error stays a 500.
    cause: BaseException | None = exc.orig
    while cause is not None and not isinstance(cause, OverflowError):
        cause = cause.__cause__
    if cause is None:
        raise exc
    return await _id_out_of_range(request, cause)


_app_version_cache: tuple[float, str] | None = None  # (index.html mtime, content hash)


@lru_cache(maxsize=1)
def _treg_version() -> str:
    """The released package version, read from installed metadata.

    Read directly rather than through `cli.cli_version`, which does the same thing: importing
    `treg.cli` here costs ~200ms on first call and pulls the entire CLI into the server process for
    one string. Cached because package metadata cannot change while the process runs.
    """
    try:
        from importlib.metadata import version

        return version("tools-registry")
    except Exception:  # noqa: BLE001 — an editable/source run has no installed metadata
        return "dev"


def _app_version() -> str:
    """A stamp that changes with every deploy of the dashboard bundle: a hash of index.html,
    re-derived when the file's mtime moves (so dev --reload picks up edits too). Long-lived tabs
    compare this against the value they booted with and offer a refresh when it drifts."""
    global _app_version_cache
    index = _WEB_DIR / "dashboard" / "index.html"
    try:
        mtime = index.stat().st_mtime
    except OSError:
        return "dev"
    if _app_version_cache is None or _app_version_cache[0] != mtime:
        digest = hashlib.sha256(index.read_bytes()).hexdigest()[:12]
        _app_version_cache = (mtime, digest)
    return _app_version_cache[1]


@app.get("/meta", response_model=meta_responses.Meta)
async def meta(response: Response) -> dict:
    """Open: what the dashboard needs to render correct, shareable snippets — the public proxy URL
    (so copy/paste snippets use the real domain, not whatever origin the browser happens to be on)
    — plus the bundle version, so an open tab can detect a new deploy and offer a refresh.

    `treg_version` and `app_version` answer DIFFERENT questions and both are worth having.
    `app_version` hashes the dashboard entry and rollout policy: it changes with either, which is
    what an open tab compares to offer a refresh. `treg_version` is the released package version,
    which is what a release check needs — after publishing 0.9.0 there was no way to confirm from the
    live path which version was actually serving, only the commit id.
    """
    s = get_settings()
    # The hosting health check reads this path: 503 keeps a worker that cannot check people
    # requests out of service (docs/context/architecture/suppression.md).
    if not call_suppression.ready():
        response.status_code = 503
    return {"public_url": s.public_url.rstrip("/"), "github": bool(s.github_client_id),
            "google": bool(s.google_client_id), "app_version": _app_version(),
            "treg_version": _treg_version(),
            # public ingestion key — only present when this deployment opts in (self-hosters send nothing)
            "posthog_key": s.posthog_key, "posthog_host": s.posthog_page_host if s.posthog_key else "",
            # public workspace id — only present when this deployment opts in (self-hosters load no widget)
            "intercom_app_id": s.intercom_app_id,
            # Whether the hub routes exist here at all (TREG_HUB_ENABLED), so the dashboard asks
            # them nothing when they would only answer 404. Per-team access is still probed.
            "hub": bool(s.hub_enabled),
            # Providers this deployment paused (TREG_PAUSED_PROVIDERS), with the message to show.
            "paused_providers": oauth_providers.paused_listing(),
            # Config only, no database: lets the top-bar referral entry name the reward on every page
            # without calling GET /referrals, which mints a code and runs the payout sweep.
            "referral": {"referrer_micro": int(s.referral_referrer_micro),
                         "referred_micro": int(s.referral_referred_micro)}}


@app.get("/providers.json", include_in_schema=False)
async def providers_catalog() -> dict:
    """Open: the provider catalog `treg upload` uses to detect env keys → tools. Served so the CLI can
    refresh it centrally (add a provider here → every CLI picks it up) with its bundled copy as fallback.
    See [env-import](../docs/context/interface/env-import.md)."""
    from . import providers as prov
    return {"version": prov.CATALOG_VERSION, "providers": prov.CATALOG}


router.routes.extend(catalog_routes.public_router.routes)
router.routes.extend(web_routes.catalog_pages_router.routes)

TOOLREQ_HIT_NS = "toolreq"
TOOLREQ_RATE_MAX = 10          # filings per IP per window
TOOLREQ_RATE_WINDOW_S = 3600   # 1 hour
TOOLREQ_SOURCES = {"web", "cli", "mcp", "claude-connector", "api"}


class ToolRequestIn(BaseModel):
    capability: str          # what they wanted — "Ahrefs backlinks", "flight prices", a provider name
    query: str = ""          # the catalog search that came up empty (agents auto-fill this)
    note: str = ""
    contact: str = ""        # optional reach-back; free text, unverified
    source: str = "web"      # web | cli | mcp | claude-connector | api


@app.post("/tool-requests", include_in_schema=False)
async def create_tool_request(
    body: ToolRequestIn,
    request: Request,
    x_treg_token: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Open: file a "the catalog doesn't have X" report. No auth on purpose — the filer is most
    often an agent that just got zero search results and holds no token, and a signup wall here
    costs exactly the demand signal the catalog team wants. Per-IP rate limiting (ratestore) is
    the abuse valve; field caps bound the row.

    Identity is attribution, never authorization: when the caller happens to be signed in (token
    or same-origin session), the row records who asked so they can be told when it lands — a
    forged cross-origin cookie POST gets stored as anonymous, not rejected, hence the
    `_same_origin` gate on the cookie path only."""
    await ratestore.sweep(db, TOOLREQ_HIT_NS)
    if not await ratestore.rate_check(db, TOOLREQ_HIT_NS,
                                      ratestore.ip_limit(_client_ip(request), TOOLREQ_RATE_MAX),
                                      TOOLREQ_RATE_WINDOW_S):
        await db.commit()  # persist the sweep even on reject
        raise HTTPException(status_code=429, detail="too many tool requests from here — try again later")
    capability = body.capability.strip()
    if not capability:
        raise HTTPException(status_code=422, detail="say what tool/capability you need")
    if len(capability) > 200:
        raise HTTPException(status_code=422, detail="capability is a headline — keep it under 200 chars")
    org_id, user_email = None, ""
    if x_treg_token:
        m = await _membership_by_token(x_treg_token, db)
        user = await db.get(User, m.user_id) if m else await _user_from_identity_token(x_treg_token, db)
        if user is not None and not user.suspended:
            org_id, user_email = (m.org_id if m else None), user.email
            if m is None:
                claims = identity_session.read_identity_claims(x_treg_token)
                org = await _resolve_org((claims or {}).get("org", ""), db)
                membership = (await db.execute(select(Membership).where(
                    Membership.user_id == user.id,
                    Membership.org_id == org.id,
                ))).scalar_one_or_none() if org is not None else None
                if membership is not None:
                    key = await managed_keys.ensure_default_key(db, membership, user)
                    if key is not None and key.state == managed_keys.ACTIVE:
                        org_id = membership.org_id
    elif treg_session and _same_origin(request):
        user = await _user_from_session(treg_session, db)
        if user is not None:
            user_email = user.email
    query = body.query.strip()[:300]
    source = body.source if body.source in TOOLREQ_SOURCES else "api"
    row = ToolRequest(
        org_id=org_id,
        user_email=user_email,
        capability=capability,
        query=query,
        note=body.note.strip()[:2000],
        contact=body.contact.strip()[:200],
        source=source,
    )
    db.add(row)
    await db.commit()
    filed = row.id
    await db.close()
    # The Claude directory surface drops the matches (its schema is the submitted one).
    matches = ({} if source == "claude-connector"
               else await search_app.request_reply_off_loop(
                   capability, query, catalog_routes._provider_display,
                   cap_key=search_app.request_cap_key(org_id, user_email, _client_ip(request))))
    return {"id": filed, "status": "received",
            "note": "logged — requests steer which provider gets keyed next", **matches}


view_routes.renders(create_tool_request)(catalog_routes.tool_request_view)

router.routes.extend(feedback_routes.app.routes)
router.routes.extend(cli_client_routes.app.routes)
router.routes.extend(hub_routes.app.routes)
router.routes.extend(media_routes.app.routes)
router.routes.extend(auth_routes.social_router.routes)
router.routes.extend(auth_routes.cli_router.routes)         # CLI pairing
router.routes.extend(auth_routes.session_router.routes)
router.routes.extend(auth_routes.email_router.routes)       # email OTP
router.routes.extend(auth_routes.invite_router.routes)
router.routes.extend(web_routes.site_router.routes)
router.routes.extend(lifecycle_email_routes.app.routes)
router.routes.extend(auth_routes.oauth_server_router.routes)
router.routes.extend(web_routes.public_docs_router.routes)
router.routes.extend(auth_routes.token_router.routes)       # caller auth: token = a Membership


def _require_local_run(caller: Caller) -> None:
    """Gate the LOCAL run tier on the member's `local_run_enabled` (owner exempt). Off → server only."""
    if caller.role != "owner" and not caller.membership.local_run_enabled:
        raise HTTPException(status_code=403, detail=(
            "local execution is disabled for you — run on the server instead (`treg run --server`), "
            "or ask an admin to enable local runs for your account"))


router.routes.extend(org_routes.signup_router.routes)
router.routes.extend(auth_routes.grants_router.routes)
router.routes.extend(org_routes.org_entry_router.routes)
router.routes.extend(org_routes.invite_entry_router.routes)
router.routes.extend(onboard_routes.onboard_entry_router.routes)
router.routes.extend(onboard_routes.onboard_teammate_router.routes)
router.routes.extend(org_routes.invite_management_router.routes)
router.routes.extend(org_routes.member_list_router.routes)
router.routes.extend(org_routes.org_usage_router.routes)
router.routes.extend(billing_routes.balance_router.routes)
router.routes.extend(org_routes.tag_controls_router.routes)
router.routes.extend(billing_routes.billing_router.routes)
router.routes.extend(referral_routes.router.routes)
router.routes.extend(billing_routes.webhook_router.routes)
router.routes.extend(enterprise_sso_routes.router.routes)
router.routes.extend(org_routes.member_management_router.routes)
router.routes.extend(org_routes.machine_identity_router.routes)
router.routes.extend(api_key_routes.router.routes)
router.routes.extend(provider_resource_routes.router.routes)


router.routes.extend(org_routes.projects_router.routes)


class CapabilityPinIn(BaseModel):
    capability: str
    provider: str


@app.get("/orgs/{org_id}/pins", response_model=list[local_run_responses.CapabilityPinView])
async def list_capability_pins(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> list[dict]:
    """The team's provider choices, per capability. Readable by any member — an agent has to know
    what it is allowed to call, and finding out by being refused is a wasted round-trip."""
    if caller.org_id != org_id:      # the token IS the membership (same rule as every org route)
        raise HTTPException(status_code=403, detail="not a member of this org")
    rows = (await db.execute(select(CapabilityPin).where(CapabilityPin.org_id == org_id)
                             .order_by(CapabilityPin.capability))).scalars().all()
    return [{"id": r.id, "capability": r.capability, "provider": r.provider,
             "created_by": r.created_by, "created_at": r.created_at} for r in rows]


@app.post("/orgs/{org_id}/pins", response_model=local_run_responses.CapabilityPinSet)
async def set_capability_pin(
    org_id: int, body: CapabilityPinIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Pin a capability to one provider for the whole team (admin+). Re-pinning replaces.

    Both halves are validated against the catalog: an unknown capability, or a provider that does
    not actually serve it, would be a rule that silently blocks every call to a job the team
    genuinely uses — a typo must fail here, loudly, not at 3am in an agent's log."""
    _require_admin_of(org_id, caller)
    cat = catalog_store.load()
    serving = cat.for_capability(body.capability)
    if not serving:
        raise HTTPException(status_code=422, detail=f"unknown capability {body.capability!r}")
    providers = sorted({e["provider"] for e in serving})
    if body.provider not in providers:
        raise HTTPException(status_code=422, detail=(
            f"{body.provider!r} does not serve {body.capability!r} — "
            f"these do: {', '.join(providers)}"))
    # Read the caller's email NOW, as a plain string. A rollback below expires every ORM instance
    # behind `caller`, and touching one afterwards lazy-loads outside the async context —
    # MissingGreenlet.
    who = caller.email
    row = (await db.execute(select(CapabilityPin).where(
        CapabilityPin.org_id == org_id,
        CapabilityPin.capability == body.capability))).scalars().first()
    if row is None:
        row = CapabilityPin(org_id=org_id, capability=body.capability, provider=body.provider,
                            created_by=who)
        db.add(row)
    else:
        row.provider, row.created_by = body.provider, who
    try:
        await db.commit()
    except IntegrityError:
        # Lost the race to another admin (or another web worker). The UNIQUE index is what actually
        # prevents the duplicate; this makes losing look like the sequential path — re-apply onto
        # the winner's row rather than handing back a 500 for a pin that plainly succeeded.
        await db.rollback()
        row = (await db.execute(select(CapabilityPin).where(
            CapabilityPin.org_id == org_id,
            CapabilityPin.capability == body.capability))).scalars().first()
        if row is None:
            raise
        row.provider, row.created_by = body.provider, who
        await db.commit()
    return {"capability": body.capability, "provider": body.provider,
            "alternatives": [p for p in providers if p != body.provider]}


@app.delete("/orgs/{org_id}/pins", response_model=local_run_responses.CapabilityPinCleared)
async def clear_capability_pin(
    org_id: int, capability: str = Query(..., min_length=1, max_length=200),
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Remove a pin (admin+) — the capability goes back to the caller's choice.

    The capability is a QUERY parameter, not a path segment, and that is a safety decision rather
    than a style one. As `/orgs/{id}/pins/{capability}` it was one keystroke from a catastrophe:
    every normalizing HTTP client (httpx included) rewrites `/orgs/1/pins/..` to `/orgs/1` BEFORE
    sending it — which is DELETE /orgs/{id}, the delete-the-team route. `treg org unpin ..` really
    did destroy an org in testing. Server-side validation cannot defend against it, because the
    rewrite happens in the client; taking the value out of the path removes the class entirely."""
    _require_admin_of(org_id, caller)
    rows = (await db.execute(select(CapabilityPin).where(
        CapabilityPin.org_id == org_id, CapabilityPin.capability == capability))).scalars().all()
    if not rows:
        raise HTTPException(status_code=404, detail=f"no pin for {capability!r}")
    for row in rows:      # all of them, in case a duplicate predates the unique index
        await db.delete(row)
    await db.commit()
    return {"capability": capability, "pinned": False}


router.routes.extend(org_routes.policy_router.routes)
router.routes.extend(resources_routes.crud_router.routes)


# Redact obvious credentials a user might type INLINE (`treg run x -- --token sk_live_…`) before the
# argv is persisted to the audit log — known key prefixes, any high-entropy token, JWTs, AND the value
# that follows a credential-looking flag (so a SHORT password like `--password hunter2` is masked too).
_ARGV_SECRET_RE = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|glpat|AKIA|ASIA|AIza|xox[baprs])[A-Za-z0-9_\-]{6,}\b"
    # JWT (base64url with dots). `\b` and the POSSESSIVE `++` are load-bearing, not tidying: without
    # the anchor, input like "eyJeyJeyJ…" offers a fresh start position every three characters and
    # each one scans forward for a `.`, which is quadratic. Anchoring leaves one start; `++` removes
    # backtracking within an attempt (it cannot change what matches here — the class excludes `.`,
    # so the run always ends at the first one). Same shape guards the argv rule below.
    r"|\beyJ[A-Za-z0-9_\-]++\.[A-Za-z0-9_.\-]{8,}"
    r"|\b[A-Za-z0-9_\-]{24,}\b")  # any 24+ high-entropy run — deliberately over-masks (git SHAs, UUIDs)
                                  # since in an audit log a false mask is harmless but a real key isn't
_CRED_FLAG = r"--?(?:token|password|passwd|pass|pwd|api[-_]?key|secret|auth|bearer|credential)s?"
_CRED_FLAG_EQ_RE = re.compile(rf"({_CRED_FLAG})=\S+", re.I)
_CRED_FLAG_BARE_RE = re.compile(rf"^{_CRED_FLAG}$", re.I)


def _redact_argv_list(argv: list[str]) -> list[str]:
    """Per-element redaction that also masks the element FOLLOWING a bare credential flag."""
    out: list[str] = []
    mask_next = False
    for a in argv:
        if mask_next:
            out.append("***"); mask_next = False; continue
        if _CRED_FLAG_BARE_RE.match(a):          # `--password` `hunter2` → mask the value that follows
            out.append(a); mask_next = True; continue
        a = _CRED_FLAG_EQ_RE.sub(r"\1=***", a)   # `--password=hunter2`
        out.append(_ARGV_SECRET_RE.sub("***", a))
    return out


def _redact_argv(argv: list[str]) -> str:
    return " ".join(_redact_argv_list(argv))[:500]


class GrantIn(BaseModel):
    argv: list[str] = []  # the CLI args the member is about to run (deny-checked + audited)


class RunReportIn(BaseModel):
    audit_id: int      # the grant's audit row — proves this report follows a real grant
    exit_code: int
    verdict: str       # ok | credential_invalid | unknown_error (client matched stderr locally)


async def _grant_audit(db: AsyncSession, caller: Caller, tool_name: str, method: str, path: str,
                       status: int, client: str = "") -> int:
    """A SYNCHRONOUS audit row (unlike record_call): the grant returns its audit id so the
    run-report can prove it follows a real grant. One insert; this is not the hot proxy path."""
    # `callrecord` has no foreign key to `org` (data-model.md): the guard keeps a team's deletion
    # from leaving this row behind.
    if not await team_guard.share_if_there(db, caller.org_id, guard=team_guard.AUDIT_GUARD):
        raise HTTPException(404, "team not found")
    rec = CallRecord(org_id=caller.org_id, user_email=caller.email, tool_name=tool_name,
                     method=method, path=path[:500], status_code=status, kind="local_run",
                     client=client, tags=dict(caller.membership.pinned_tags or {}) or None,
                     api_key_id=caller.api_key.id if caller.api_key else None,
                     api_key_name=caller.api_key.name if caller.api_key else None,
                     api_key_prefix=caller.api_key.safe_prefix if caller.api_key else None)
    db.add(rec)
    await db.commit()
    return rec.id


@app.post("/tools/{name}/grant", response_model=local_run_responses.LocalRunGrant)
async def grant_local_run(
    name: str,
    body: GrantIn,
    request: Request,
    caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Mint the process material for ONE local run of this tool's CLI: the audited, owner-opt-in
    exception to "values are never returned". OAuth secrets release only the expiring leaf; the
    deny check happens here, where the secret lives. Unlike /call (which injects server-side and
    leaks nothing), a grant HANDS the credential value to the caller's machine — so it needs member+
    (a viewer may call but not extract). Loosening this to a per-tool run ACL is a future policy knob."""
    _require_can_register(caller)
    from . import providers as prov
    tool = (await db.execute(select(Tool).where(Tool.org_id == caller.org_id, Tool.name == name))).scalar_one_or_none()
    if tool is None:
        raise HTTPException(status_code=404, detail="tool not found")
    _require_tool_use_http(caller, tool)
    _require_local_run(caller)
    await _enforce_deny(caller, tool.base_url, "", db, tool.project_id)
    await _enforce_daily_cap(caller, db)
    catalog_cli = (prov.match_skill(tool.name) or {}).get("cli")
    profile = localrun.effective_profile(tool, catalog_cli)
    if profile is None:
        raise HTTPException(status_code=409, detail=(
            f"treg doesn't know how to inject credentials into {tool.name!r}. Add a \"cli\" block to the "
            'skill\'s treg.json — template: {"cli": {"bin": "' + tool.name + '", '
            '"inject": [{"secret": "<local secret name>", "via": "env", "name": "<ENV_VAR>"}]}}'))
    if profile.get("unsupported"):
        raise HTTPException(status_code=409, detail=f"{tool.name}: {profile.get('reason', 'this CLI cannot be injected')}")
    if not profile.get("enabled"):
        raise HTTPException(status_code=403, detail=(
            f"local runs are disabled for {tool.name!r} — an owner/admin can enable them: "
            f"treg tool update {tool.name} --local-run on"))
    denied = localrun.check_deny(profile, body.argv)
    if denied:
        pattern, source = denied
        await _grant_audit(db, caller, tool.name, "DENY", _redact_argv(body.argv), 403, _client_of(request))
        raise HTTPException(status_code=403, detail=(
            f"denied by {source}: pattern {pattern!r}. The skill's creator controls this list "
            "(cli.deny in treg.json)."))
    # Runner-proof gate. Handing a member a secret they do NOT own - a shared-key tool they may
    # RUN but not SEE - is allowed only for the isolated treg-run runner, which proves itself with a
    # value the member can't read (`X-Treg-Run-Proof`). A direct member call has no proof, so the raw
    # value never reaches the member's eyes. Owned secrets (or an admin) skip this — you can read a key
    # you already hold.
    inject_sids = {localrun._resolve_secret_id(e, tool) for e in profile.get("inject") or []}
    needs_proof = False
    if not _role_at_least(caller.role, "admin"):
        for sid in (s for s in inject_sids if s is not None):
            sec = await get_team_secret(db, sid)
            if sec is not None and sec.owner != caller.email:
                needs_proof = True
                break
    if needs_proof:
        proof = get_settings().run_proof
        supplied = request.headers.get("X-Treg-Run-Proof", "")
        if not (proof and hmac.compare_digest(supplied, proof)):
            await _grant_audit(db, caller, tool.name, "DENY", _redact_argv(body.argv), 403, _client_of(request))
            raise HTTPException(status_code=403, detail=(
                "this tool uses another member's key — running it needs the isolated treg-run runner "
                "(an admin sets it up once: `sudo treg setup-local-run --run-proof …`). A direct grant "
                "can't expose someone else's key value to you."))
    try:
        rendered = await localrun.render_grant(tool, profile, db, request.app.state.http)
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # a failed oauth refresh must read clearly, like /call
        raise HTTPException(status_code=502, detail=f"oauth refresh failed: {exc}") from exc
    audit_id = await _grant_audit(db, caller, tool.name, "GRANT", _redact_argv(body.argv), 200, _client_of(request))
    warnings = list(profile.get("warnings") or [])
    ttl = rendered["ttl_seconds"]
    if ttl is not None and ttl <= 0:
        warnings.append("the injected token appears already expired — the run will likely fail; "
                        "an owner may need to reconnect it (treg oauth connect)")
    elif ttl is not None:
        warnings.append(f"the injected token expires in ~{max(1, ttl // 60)} min — "
                        "long-running commands may outlive it")
    return {
        "bin": profile.get("bin", tool.name),
        "inject": rendered["items"],  # delivery-tagged items — the client applies each (env/argv/broker)
        "ttl_seconds": rendered["ttl_seconds"],
        "install": profile.get("install"),
        "noninteractive": profile.get("noninteractive") or [],
        "warnings": warnings,
        "errors": profile.get("errors") or [],
        # Scrub the injected value from the CLI's output when the member doesn't OWN the key (a shared
        # key run through the isolated runner) — so a CLI feature (`gh auth token`, an env dump) can't be
        # used to print it back. Owned/admin runs skip it (you may see your own key) and keep a raw TTY.
        "redact_output": needs_proof,
        "audit_id": audit_id,
    }


@app.post("/tools/{name}/run-report", response_model=local_run_responses.LocalRunReport)
async def report_local_run(
    name: str,
    body: RunReportIn,
    caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """The client's post-run verdict (it matches stderr against the grant's error patterns LOCALLY
    and sends only this enum — raw output never leaves the machine). credential_invalid flips the
    granted secrets to invalid via the same health fields the runner uses."""
    _require_can_register(caller)  # marking a credential invalid is a register-tier action, not a read
    if body.verdict not in localrun.VERDICTS:
        raise HTTPException(status_code=422, detail=f"verdict must be one of {localrun.VERDICTS}")
    grant_rec = await db.get(CallRecord, body.audit_id)
    # Bind the report to the SAME user who received the grant — otherwise a member could invalidate
    # another user's secrets (a DoS) by guessing a sequential audit_id.
    if (grant_rec is None or grant_rec.org_id != caller.org_id or grant_rec.method != "GRANT"
            or grant_rec.tool_name != name or grant_rec.user_email != caller.email):
        raise HTTPException(status_code=404, detail="no matching grant for that audit_id")
    tool = (await db.execute(select(Tool).where(Tool.org_id == caller.org_id, Tool.name == name))).scalar_one_or_none()
    if tool is None:
        raise HTTPException(status_code=404, detail="tool not found")
    marked: list[str] = []
    if body.verdict == "credential_invalid":
        from . import providers as prov
        profile = localrun.effective_profile(tool, (prov.match_skill(tool.name) or {}).get("cli")) or {}
        # Mark only the credentials this run actually INJECTED (the ones the CLI used) — not every HTTP
        # binding — and never a `param` (it's config, not a credential; mirrors health.run_all's guard).
        sids = {localrun._resolve_secret_id(e, tool) for e in profile.get("inject") or []}
        now = _utcnow_naive()
        for sid in [s for s in sids if s is not None]:
            secret = await get_team_secret(db, sid)
            if secret is not None and secret.org_id == caller.org_id and secret.kind != "param":
                secret.health_status = "invalid"
                secret.health_detail = f"local run of {tool.name} reported an auth failure (exit {body.exit_code})"
                secret.health_checked_at = now
                marked.append(secret.name)
    await _grant_audit(db, caller, tool.name, "REPORT", f"exit={body.exit_code} verdict={body.verdict}", 200)
    return {"ok": True, "marked_invalid": marked}


router.routes.extend(resources_routes.skill_router.routes)


@app.get("/calls", response_model=list[activity_responses.CallRow])
async def list_calls(
    request: Request, limit: int = 50, days: int | None = None, before_id: int | None = None,
    api_key_id: int | None = None,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_report_session)
) -> list[dict]:
    """This team's recent calls. `days` windows it and `before_id` pages backwards — a builder
    reconciling a month cannot do it through a newest-first limit alone.

    Analytics, NOT an invoice: these rows are written fire-and-forget and the queue sheds them under
    load. Money comes from `/orgs/{id}/usage/by-tag`, which reads the ledger. A page is up to 500
    whole rows scattered over the audit table, so it reads like a dashboard report: on the replica
    when one is configured, behind the report gate (`429 report_busy` with `Retry-After`).

    With `X-Treg-End-User`, only the calls made as that end user, of the last 7 days.
    """
    end_user = request.headers.get(END_USER_HEADER)
    limit = max(1, min(limit, 500))
    # The failure-evidence columns are not in the response below and are not fetched either: they are
    # the two wide columns on this table, this endpoint returns up to 500 rows, and a column nobody
    # reads should not cross the wire. Deferring also means adding them to the payload later has to be
    # a deliberate edit in two places, not an accident in one.
    # Keep owned free polling in diagnostic audit, but out of Activity before applying the limit.
    q = (select(CallRecord)
         .options(defer(CallRecord.error_request), defer(CallRecord.error_response))
         .where(CallRecord.org_id == caller.org_id, CallRecord.kind != "async_poll",
                *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags),
                *end_user_app.call_predicates(caller.org_id, end_user)))
    if end_user is not None:
        q = q.where(CallRecord.created_at >= _utcnow_naive() - timedelta(days=end_user_app.CALL_LIST_DAYS))
    if days is not None:
        q = q.where(CallRecord.created_at >= _day_start_utc() - timedelta(days=max(1, min(days, 365)) - 1))
    if before_id is not None:
        q = q.where(CallRecord.id < before_id)
    if api_key_id is not None:
        q = q.where(CallRecord.api_key_id == api_key_id)
    rows = (await db.execute(q.order_by(CallRecord.id.desc()).limit(limit))).scalars().all()
    # A metered async submission audited its RESERVE as the charge. The task record is the account
    # of what happened afterwards (settled, refunded, timed out) and what the caller bought.
    await db.close()  # release the request session before terminal archive object I/O
    stored_terminal: set[str] = set()
    tasks = await async_task_app.views_for(
        caller.org_id, [c.call_ref for c in rows if c.call_ref and c.credential_tier == "platform"],
        pinned_tags=caller.membership.pinned_tags, stored_ids=stored_terminal)
    return [activity_routes.call_row(c, tasks.get(c.call_ref),
                                     has_terminal=bool(c.call_ref and c.call_ref in stored_terminal))
            for c in rows]


RESULT_PAGE_MAX_CHARS = 2_097_152


@app.get("/calls/{call_id}/result", response_model=activity_responses.CallResult, response_model_exclude_unset=True)
async def get_call_result(
    call_id: str, request: Request, caller: Caller = Depends(require_member),
    offset: int | None = Query(None, ge=0),
    limit: int | None = Query(None, ge=1, le=RESULT_PAGE_MAX_CHARS),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """What one of this team's calls asked and what came back — the archive's copy.

    `call_id` is either the audit row's numeric `id` or the `X-Treg-Call-Id` the call returned (a
    32-hex call ref; a short all-digit value is the row id).

    A 2xx answer the archive recorded has one (see docs/context/architecture/archive.md): a metered
    platform call, or an own-key call whose answer fit the size cap while recording was on. The
    audit row keeps the identities of the stored bytes; an answer is returned with treg's own
    credentials for its provider masked, and a metered one as its caller received it: where treg
    removes the provider's reported charge, without it unless this request sends
    `X-Treg-Keep-Reported-Charge: true`. Own-tool calls are
    relayed without being stored, a failed call never is, and the redacted failure evidence stays admin-only — `stored` is false
    with a `note` saying which. A routed call's answer is its children's: its row lists them in
    `children`, each readable here by its call ref. The request shape is the vendor-facing one
    BEFORE credential injection, so no secret can appear in it.

    A settled async submission can return its terminal JSON from the archive without an audit
    pointer. While settlement is pending, the receipt says so.

    The answer is whole unless `offset` or `limit` asks for a page: `limit` characters of the
    answer from `offset`, with `offset`, `total_chars` and `next_offset` (null on the last page) in
    `response`. Pages are cut after masking, so they join back into the whole answer; past the
    first page the request is left out.
    """
    of_end_user = end_user_app.call_predicates(caller.org_id, request.headers.get(END_USER_HEADER))
    row = (await db.execute(
        select(CallRecord)
        .options(defer(CallRecord.error_request), defer(CallRecord.error_response))
        .where(CallRecord.org_id == caller.org_id,
               CallRecord.id == int(call_id) if call_id.isdigit() and len(call_id) < 19
               else CallRecord.call_ref == call_id,
               *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags), *of_end_user))).scalars().first()
    if row is None:
        raise HTTPException(status_code=404, detail="no call with that id")
    out = {"id": row.id, "call_ref": row.call_ref, "endpoint_id": row.endpoint_id,
           "provider": row.provider, "credential_tier": row.credential_tier,
           "method": row.method, "path": row.path, "status_code": row.status_code,
           "cached": row.cached, "created_at": row.created_at.isoformat() if row.created_at else None,
           "stored": False, "note": None, "request": None, "response": None}
    if not row.archive_key_hash or not row.archive_content_hash:
        if row.call_ref and row.credential_tier == "platform" and 200 <= row.status_code < 300:
            task_status = (await db.execute(
                select(AsyncTaskRecord.status).where(
                    AsyncTaskRecord.org_id == caller.org_id, AsyncTaskRecord.call_id == row.call_ref,
                    *pinned_tag_predicates(AsyncTaskRecord.tags, caller.membership.pinned_tags),
                ))).scalar_one_or_none()
            if task_status == asynctasks.PENDING:
                out["note"] = "not stored yet: the async task is still pending"
                return out
            if task_status == asynctasks.RELEASED:
                out["note"] = "not stored: the async task failed, so there is no terminal answer on file"
                return out
            if task_status == asynctasks.TIMED_OUT:
                out["note"] = "not stored: the async task timed out before producing a terminal answer"
                return out
            if task_status == asynctasks.SETTLED:
                await db.close()
                answers = await archive.load_terminal_snapshots([(row.call_ref, row.endpoint_id)])
                if (terminal := answers.get(row.call_ref)) is None:
                    out["note"] = "not stored: the async task settled and no terminal answer is on file"
                    return out
                status, raw = terminal
                # AsyncTaskRecord only exists for metered platform calls; CallRecord.cost_charged_micro is backfilled asynchronously.
                masked = call_service.stored_answer_for_caller(
                    row.provider, row.endpoint_id, raw, request.headers, metered=True,
                )
                try:
                    text = masked.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                out["stored"] = True
                out["response"] = {"status_code": status, "media_type": "application/json",
                                   "body_text": text, "size_bytes": len(masked)}
                if offset is not None or limit is not None:
                    _page_result(out, offset or 0, limit or RESULT_PAGE_MAX_CHARS)
                return out
        if row.credential_tier == "routed" and row.call_ref:
            since = await audit.child_rows_since(db, row)
            children = (await db.execute(
                select(CallRecord.id, CallRecord.call_ref, CallRecord.endpoint_id, CallRecord.provider,
                       CallRecord.status_code, CallRecord.archive_key_hash)
                .where(CallRecord.org_id == caller.org_id,
                       CallRecord.created_at >= since,
                       CallRecord.created_at <= row.created_at,
                       CallRecord.call_ref.startswith(f"{row.call_ref}:", autoescape=True),
                       *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags), *of_end_user)
                .order_by(CallRecord.id))).all()
            out["children"] = [{"id": c.id, "call_ref": c.call_ref, "endpoint_id": c.endpoint_id,
                                "provider": c.provider, "status_code": c.status_code,
                                "has_result": c.archive_key_hash is not None} for c in children]
            out["note"] = ("not stored here: a routed call's answer is its child calls'; read one "
                           "with GET /calls/<child call_ref>/result" if children else
                           "not stored here: a routed call's answer is its child calls', and none "
                           "is on file")
        elif row.credential_tier != "platform":
            out["note"] = ("not stored: calls on your own tools are relayed without being kept, "
                           "and an own-key answer is kept only when it fit the archive's size "
                           "cap while recording was on")
        elif not (200 <= row.status_code < 300):
            out["note"] = "not stored: the call failed, so there is no answer on file"
        else:
            out["note"] = "not stored: recording was off when this call was made"
        return out
    key_hash, body_hash = row.archive_key_hash, row.archive_content_hash
    await db.close()
    found = await archive.resolve_result(key_hash, body_hash)
    if found is None:
        out["note"] = "expired: this answer is no longer on file"
        return out
    out |= found
    if not found["stored"]:
        out["note"] = ("hash-only: the provider's licence or the size cap did not allow keeping "
                       "the bytes")
    elif (text := (found.get("response") or {}).get("body_text")) is not None:
        out["response"]["body_text"] = call_service.stored_answer_for_caller(
            row.provider, row.endpoint_id, text.encode("utf-8"), request.headers,
            metered=row.cost_charged_micro is not None and 200 <= row.status_code < 300,
        ).decode("utf-8")
    if offset is not None or limit is not None:
        _page_result(out, offset or 0, limit or RESULT_PAGE_MAX_CHARS)
    return out


def _page_result(out: dict, start: int, size: int) -> None:
    response = out.get("response") or {}
    if (text := response.get("body_text")) is None:
        return
    end = min(start + size, len(text))
    response.update(body_text=text[start:end], offset=start, total_chars=len(text),
                    next_offset=end if end < len(text) else None)
    if start > 0:
        out["request"] = None


@app.get("/calls/{call_ref}", response_model=activity_responses.CallLookup)
async def get_call(
    call_ref: str, request: Request, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> dict:
    """One call by the `X-Treg-Call-Id` it returned — the join key for a builder's own records.

    Also reports the LEDGER's view of the same reference, because that is the durable one: the audit
    row is fire-and-forget and may have been shed, while the money entries were written synchronously.
    A 404 here therefore means "no audit row", not "this call never happened" — check `ledger` in the
    body before concluding anything about money.

    With `X-Treg-End-User`, only a call made as that end user. Only the audit row names the end user,
    so without it the answer is a 404, ledger included.
    """
    of_end_user = end_user_app.call_predicates(caller.org_id, request.headers.get(END_USER_HEADER))
    # This view does not use failure evidence; forbid an accidental lazy load of those wide fields.
    row = (await db.execute(
        select(CallRecord)
        .options(defer(cast(QueryableAttribute, CallRecord.error_request), raiseload=True),
                 defer(cast(QueryableAttribute, CallRecord.error_response), raiseload=True))
        .where(CallRecord.org_id == caller.org_id, CallRecord.call_ref == call_ref,
               *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags),
               *of_end_user))).scalars().first()
    if row is None and of_end_user:
        raise HTTPException(status_code=404, detail="no call with that id")
    # Before the ledger: a fold commits the charge's removal with its settle entry, so a fold in
    # between moves the call into the next read, never out of both.
    queued = (await db.execute(select(CallCharge.call_id).where(
        CallCharge.org_id == caller.org_id, CallCharge.call_id == call_ref,
        *pinned_tag_predicates(CallCharge.meta["tags"], caller.membership.pinned_tags),
    ))).scalar_one_or_none()
    if row is None and queued is None and caller.membership.pinned_tags:
        owned = (await db.execute(select(LedgerEntry.id).where(
            LedgerEntry.org_id == caller.org_id, LedgerEntry.call_id == call_ref,
            LedgerEntry.kind.in_(("reserve", "settle")),
            *pinned_tag_predicates(LedgerEntry.meta["tags"], caller.membership.pinned_tags),
        ).limit(1))).scalar_one_or_none()
        if owned is None:
            raise HTTPException(status_code=404, detail="no call with that id")
    entries = (await db.execute(select(LedgerEntry).where(
        LedgerEntry.org_id == caller.org_id, LedgerEntry.call_id == call_ref)
        .order_by(LedgerEntry.created_at))).scalars().all()
    if row is None and queued is None and not entries:
        raise HTTPException(status_code=404, detail="no call with that id")
    await db.close()
    task = (await async_task_app.views_for(
        caller.org_id, [call_ref], pinned_tags=caller.membership.pinned_tags)).get(call_ref)
    view = None
    if row is not None:
        view = {"id": row.id, "call_ref": row.call_ref, "user_email": row.user_email,
                "tool_name": row.tool_name, "method": row.method, "path": row.path,
                "status_code": row.status_code, "kind": row.kind, "client": row.client,
                "api_key_id": row.api_key_id, "api_key_name": row.api_key_name,
                "api_key_prefix": row.api_key_prefix,
                "endpoint_id": row.endpoint_id, "provider": row.provider,
                "credential_tier": row.credential_tier,
                "cost_estimated_micro": row.cost_estimated_micro,
                "cost_observed_micro": row.cost_observed_micro,
                "cost_charged_micro": activity_routes.async_charged(row, task),
                "duration_ms": row.duration_ms, "response_bytes": row.response_bytes,
                "refused_by": row.refused_by, "budget_dim": row.budget_dim,
                "budget_val": row.budget_val, "tags": row.tags,
                "created_at": row.created_at.isoformat() if row.created_at else None}
    return {
        "call": view,
        "async_task": task,
        "ledger": [{"kind": e.kind, "amount_micro": e.amount_micro, "endpoint_id": e.endpoint_id,
                    "created_at": e.created_at.isoformat() if e.created_at else None}
                   for e in entries],
        "charged_micro": sum(-e.amount_micro for e in entries if e.kind == "settle"),
    }


@app.get("/runs", response_model=list[activity_responses.RunRow])
async def list_runs(
    limit: int = 50, api_key_id: int | None = None,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    """Audit log for CLI executions (`treg run`, both tiers), scoped to the caller's org — each row
    tagged `where`: "server" (RunRecord) or "local" (a `local_run` GRANT on the member's machine).
    Local successes carry no exit code (only failures report back), so `exit_code` is null for them.
    Ids are prefixed (s/l) so the two sources never collide as list keys."""
    limit = max(1, min(limit, 500))
    server_q = select(RunRecord).where(
        RunRecord.org_id == caller.org_id,
        *pinned_tag_predicates(RunRecord.tags, caller.membership.pinned_tags))
    local_q = select(CallRecord).where(
        CallRecord.org_id == caller.org_id, CallRecord.kind == "local_run",
        CallRecord.method == "GRANT",
        *pinned_tag_predicates(CallRecord.tags, caller.membership.pinned_tags))
    if api_key_id is not None:
        server_q = server_q.where(RunRecord.api_key_id == api_key_id)
        local_q = local_q.where(CallRecord.api_key_id == api_key_id)
    server = (await db.execute(
        server_q
        .order_by(RunRecord.created_at.desc(), RunRecord.id.desc()).limit(limit)
    )).scalars().all()
    # A local run is audited as its GRANT (kind="local_run"); the redacted argv lives in `path`.
    local = (await db.execute(
        local_q
        .order_by(CallRecord.created_at.desc(), CallRecord.id.desc()).limit(limit)
    )).scalars().all()
    rows = ([activity_routes.server_run_row(r) for r in server]
            + [activity_routes.local_run_row(c) for c in local])
    rows.sort(key=lambda x: x["created_at"], reverse=True)
    return rows[:limit]


router.routes.extend(connection_routes.oauth_router.routes)
router.routes.extend(connection_routes.resources_router.routes)
router.routes.extend(connection_routes.token_router.routes)
router.routes.extend(connection_routes.management_router.routes)
router.routes.extend(connection_routes.status_router.routes)


router.routes.extend(connection_routes.health_router.routes)


router.routes.extend(admin_routes.reads_router.routes)
router.routes.extend(admin_routes.mutations_router.routes)
router.routes.extend(admin_routes.reports_router.routes)


router.routes.extend(call_routes.router.routes)
router.routes.extend(table_routes.router.routes)
router.routes.extend(task_routes.router.routes)
router.routes.extend(activity_routes.app.routes)
router.routes.extend(arena_routes.router.routes)
router.routes.extend(web_arena_routes.router.routes)
router.routes.extend(showcase_routes.router.routes)
router.routes.extend(suppression_routes.router.routes)
router.routes.extend(rankings_routes.router.routes)
router.routes.extend(compare_routes.router.routes)
router.routes.extend(images_routes.router.routes)


@app.post("/run", status_code=503)
async def run_tool_server() -> dict:
    """Server-side CLI execution is disabled for every caller."""
    raise HTTPException(status_code=503, detail="Server-side CLI execution is disabled")


# Deployment and imports keep using `treg.api:app`; the concrete assembly lives in bootstrap.
from .bootstrap import create_app  # noqa: E402

app = create_app()
# web.py handlers read this module-level `app` (app.openapi(), for one).
web_routes.app = app
