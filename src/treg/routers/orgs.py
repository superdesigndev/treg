"""Team signup and governance HTTP routes."""

import re
import sys
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import analytics, crypto, email as email_sender, health, localrun
from .. import oauth_providers
from .. import providers as _providers
from ..application import call_usage, key_spend, wrapped as wrapped_app
from ..application import enterprise_sso
from ..application import home as home_app
from ..application import images
from ..application.onboard import demo as demo_seed
from ..application import archive_erasure
from ..application import signup as signup_use_cases
from ..caller_metadata import TAG_DEFAULT, _MAX_BUDGET_DIMS, _META_KEY_RE, _client_of, _norm_client
from ..config import get_settings
from ..domain import money as ledger
from ..domain.governance import budgets as budget_policy
from ..domain.governance import access as access_policy
from ..domain.governance import usage as usage_policy
from ..domain.governance.budgets import (
    _META_MAX_KEYS,
    _budget_dims_of,
    _effective_daily_cap,
    _primary_dim_of,
)
from ..domain.governance.publicdemo import PUBLIC_DEMO_RATE_MAX, PUBLIC_DEMO_RATE_WINDOW_S
from ..domain.connections import end_users as end_user_rules
from ..domain.governance import teams
from ..domain.governance.teams import _slugify
from ..domain.identity.access import (
    AGENT_DOMAIN,
    PUBLIC_DEMO_DOMAIN,
    NoTeam,
    Caller,
    _is_agent_email,
    _is_machine_email,
    _norm_email,
    _role_at_least,
    require_identity,
    require_person,
    require_member,
)
from ..domain.identity import api_keys as managed_keys
from ..domain.identity import session as identity_session
from ..infra import team_guard
from ..infra.db import get_report_session, get_session
from ..models import (
    ROLE_RANK,
    ApiKey,
    Bundle,
    CallRecord,
    DenyRule,
    EnterpriseSSO,
    Invite,
    Membership,
    Org,
    Project,
    RunRecord,
    TagBudget,
    Tool,
    User,
)
from ..timeutil import as_naive as _as_naive
from ..timeutil import utcnow_naive as _utcnow_naive
from . import view
from .auth_helpers import require_managed_cli, trusted_public_base
from .signup_cookies import REFERRAL_COOKIE, _client_country, _forget_affiliate, _take_affiliate_click, _take_partner_code
from .views import account as account_views
from .views import toon


_day_start_utc = usage_policy._day_start_utc
_deny_match = access_policy._deny_match
_org_deny_rules = access_policy._org_deny_rules


INVITE_TTL_DAYS = 7  # invite codes are one-time AND expire after this many days

sys.modules.setdefault("treg.routers.providers", _providers)


class OrgIn(BaseModel):
    name: str
    # An affiliate partner's code typed at a CLI or agent signup (`treg org create --ref`): a Dub
    # partner's link key, allowlisted. Never a friend-referral code; that comes only from `?ref=`.
    ref: str = ""


class InviteIn(BaseModel):
    email: str
    role: str = "member"
    expires_days: int = INVITE_TTL_DAYS
    # Access to seed onto the membership on accept: tool_access None = all tools, a list = the allowed
    # tool names; local_run may be turned off. Both default to the unrestricted state.
    tool_access: list[str] | None = None
    project_access: list[str | int] | None = None  # None = the whole org; slugs/ids = the scoped set
    local_run_enabled: bool = True
    landing: str | None = None  # a shared detail page ("/app/skills/<name>") to land on after sign-in


# Landing must be one of OUR detail paths — a path-only allowlist so an emailed invite link can never
# become an open redirect (no scheme, no host, no traversal, single trailing name segment).
_LANDING_RE = re.compile(r"^/app/(skills|tools)/[A-Za-z0-9][A-Za-z0-9._%-]*$")


class AcceptIn(BaseModel):
    code: str
    email: str = ""


def _require_admin_of(org_id: int, caller: Caller) -> None:
    """The caller must be acting with THIS org's token (token = a membership) and be admin+."""
    if caller.org_id != org_id or not _role_at_least(caller.role, "admin"):
        raise HTTPException(status_code=403, detail="admin role in this org is required")


async def _known_tool_names(org_id: int, db: AsyncSession) -> set[str]:
    rows = (await db.execute(select(Tool.name).where(Tool.org_id == org_id))).all()
    return {r[0] for r in rows}


async def _known_access_names(org_id: int, db: AsyncSession) -> set[str]:
    """Everything an access list may name: tool names (the call/run gate) plus bundle names (the
    skill-visibility gate) — so a recipe-only skill can be granted even though it has no tool."""
    bundles = (await db.execute(select(Bundle.name).where(Bundle.org_id == org_id))).all()
    return await _known_tool_names(org_id, db) | {r[0] for r in bundles}


def _normalize_tool_access(names: list[str] | None, known: set[str]) -> list[str] | None:
    """Validate a requested access list against the org's tools + skills. None → None (all). A list
    must name only real tools/skills (else 422). A list covering EVERYTHING collapses to None."""
    if names is None:
        return None
    unknown = [t for t in names if t not in known]
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown tool/skill(s): {', '.join(sorted(set(unknown)))}")
    chosen = set(names)
    return None if chosen >= known and known else sorted(chosen)  # everything checked → 'all' (NULL)


async def _normalize_project_access(
    refs: list[str | int] | None, org_id: int, db: AsyncSession
) -> list[int] | None:
    """Turn slugs/ids into the stored list of project IDS, mirroring `_normalize_tool_access`:
    validate against the org's own projects (422 on unknown — never silently ignore a typo) and
    **collapse an all-projects selection back to NULL**, so a fully-scoped member keeps
    auto-inheriting projects created later."""
    if refs is None:
        return None
    known = (await db.execute(select(Project).where(Project.org_id == org_id))).scalars().all()
    by_slug = {p.slug: p.id for p in known}
    by_id = {p.id for p in known}
    ids: set[int] = set()
    for ref in refs:
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            pid = int(ref)
            if pid not in by_id:
                raise HTTPException(status_code=422, detail=f"unknown project {ref!r} in this team")
            ids.add(pid)
        elif ref in by_slug:
            ids.add(by_slug[ref])
        else:
            raise HTTPException(status_code=422, detail=f"unknown project {ref!r} in this team")
    if known and ids >= by_id:
        return None  # every project selected = unrestricted, so store it as such
    return sorted(ids)


class RoleIn(BaseModel):
    role: str


class CapIn(BaseModel):
    daily_call_cap: int  # per-user, per-day usage cap for the member; -1 = unlimited


class SpendCapIn(BaseModel):
    # micro-USD per UTC day on treg's keys. None = follow the team default; -1 = no limit.
    daily_spend_cap_micro: int | None = None


def _check_spend_cap(value: int | None, field: str, *, allow_none_limit: bool) -> None:
    if value is None:
        return
    if value < (-1 if allow_none_limit else 0):
        allowed = "-1 (no limit) or 0 or more" if allow_none_limit else "0 or more, or null for none"
        raise HTTPException(status_code=422, detail=f"{field} must be {allowed}")


async def _member_spend_view(db: AsyncSession, org: Org, memberships) -> dict[int, dict]:
    """Each member's daily spend limit (own figure and the one in force) and what counts against it
    today. One grouped query for the whole roster."""
    spent = await ledger.members_spent_since(db, org.id, usage_policy._day_start_utc())
    return {m.id: {"daily_spend_cap_micro": m.daily_spend_cap_micro,
                   "effective_daily_spend_cap_micro": budget_policy.member_daily_spend_cap(m, org),
                   "spent_today_micro": spent.get(m.id, 0)} for m in memberships}


class AccessIn(BaseModel):
    # tool_access: None = all tools (clear the restriction); a list = the ONLY tool names allowed.
    tool_access: list[str] | None = None
    # project_access: None = the whole org; a list of project SLUGS or IDS = the only projects allowed.
    # Accepts slugs because that's the human handle; stored as ids (see _normalize_project_access).
    project_access: list[str | int] | None = None
    local_run_enabled: bool = True


def _require_owner_of(org_id: int, caller: Caller) -> None:
    """Owner-only actions (change roles, delete org). Token is org-scoped, so must match."""
    if caller.org_id != org_id or caller.role != "owner":
        raise HTTPException(status_code=403, detail="owner role in this org is required")


async def _count_owners(org_id: int, db: AsyncSession) -> int:
    rows = (
        await db.execute(select(Membership).where(Membership.org_id == org_id, Membership.role == "owner"))
    ).scalars().all()
    return len(rows)


async def _used_today_by_user(db: AsyncSession, org_id: int) -> dict[str, int]:
    """{user_email: events today} for every member of the org — one grouped COUNT per table, so the
    members list gets everyone's usage without an N+1 fan-out. Spans all kinds (calls + local + server).
    Once the usage rollup has caught up, calls come from today's rollup rows plus the audit rows after
    its cursor; until then from the audit table itself."""
    since = _day_start_utc()
    counts: dict[str, int] = {}
    state = await call_usage.cursor(db)
    if state is not None and state.caught_up_at is not None:
        calls = [(email, n) for _, email, _, _, _, n, _ in await call_usage.rows(db, org_id, since)]
    else:
        calls = (await db.execute(select(CallRecord.user_email, func.count()).where(
            CallRecord.org_id == org_id, CallRecord.created_at >= since).group_by(CallRecord.user_email))).all()
    for email, n in calls:
        counts[email] = counts.get(email, 0) + n
    for email, n in (await db.execute(select(RunRecord.user_email, func.count()).where(
            RunRecord.org_id == org_id, RunRecord.created_at >= since).group_by(RunRecord.user_email))).all():
        counts[email] = counts.get(email, 0) + n
    return counts


async def _enforce_deny(
    caller: Caller, url: str, method: str, db: AsyncSession, tool_project_id: int | None = None
) -> None:
    """Block a call the org's policy forbids. Deliberately applies to EVERY role including owner: a
    deny rule is a guardrail, not a permission tier — an owner who disagrees deletes the rule rather
    than quietly bypassing it. The refusal names the rule, mirroring `localrun.check_deny`'s
    "a refusal can name its source".

    `tool_project_id` = the project of the tool this call goes through (every enforcement point has
    resolved a Tool by then). A project-scoped rule (`project_id` set) fires only on that project's
    tools; an org-wide-tool call (`tool_project_id` None) is never caught by one."""
    try:
        await access_policy.enforce_deny(caller, url, method, db, tool_project_id)
    except access_policy.AccessPolicyError as exc:
        raise HTTPException(status_code=403, detail=exc.detail) from exc


async def _usage_rollup(db: AsyncSession, org_id: int, since: datetime,
                        folded: list[call_usage.UsageRow] | None) -> dict:
    """Aggregate usage since `since` into by-user (with a per-kind split), by-tool, by-day, and totals.
    CallRecord carries `kind` ("call"/"local_run"); every RunRecord is a "server_run". Pure GROUP BY —
    no request/response bodies are read (we don't store them).

    The call side comes from `folded`, the daily rollup's rows (`application/call_usage.py`). Only
    when the rollup worker has never run is it None, and the audit table is aggregated here: ONE
    pass answers by-user, by-kind and by-tool together, and the per-day count is a second pass over
    `(org_id, created_at)`."""
    KINDS = ("call", "local_run", "server_run")
    totals = {k: 0 for k in KINDS}
    users: dict[str, dict] = {}
    tools: dict[str, int] = {}

    def _bump(email: str, kind: str, tool: str, n: int) -> None:
        u = users.setdefault(email, {"user_email": email, **{k: 0 for k in KINDS}})
        u[kind] += n
        totals[kind] += n
        tools[tool] = tools.get(tool, 0) + n

    days: dict[str, int] = {}  # func.date() → 'YYYY-MM-DD' on sqlite, a date on Postgres; str() both
    if folded is None:
        call_rows = (await db.execute(
            select(CallRecord.user_email, CallRecord.kind, CallRecord.tool_name, func.count()).where(
                CallRecord.org_id == org_id, CallRecord.created_at >= since
            ).group_by(CallRecord.user_email, CallRecord.kind, CallRecord.tool_name))).all()
        for d, n in (await db.execute(select(func.date(CallRecord.created_at), func.count()).where(
                CallRecord.org_id == org_id, CallRecord.created_at >= since
        ).group_by(func.date(CallRecord.created_at)))).all():
            days[str(d)] = days.get(str(d), 0) + n
    else:
        call_rows = [(email, kind, tool, n) for _, email, kind, tool, _, n, _ in folded]
        for d, *_, n, _ in folded:
            days[d] = days.get(d, 0) + n
    for email, kind, tool, n in call_rows:
        _bump(email, kind if kind in KINDS else "call", tool, n)  # guard an unexpected kind into "call"
    for email, tool, n in (await db.execute(
            select(RunRecord.user_email, RunRecord.bundle_name, func.count()).where(
                RunRecord.org_id == org_id, RunRecord.created_at >= since
            ).group_by(RunRecord.user_email, RunRecord.bundle_name))).all():
        _bump(email, "server_run", tool, n)

    by_user = sorted(
        ({**u, "total": sum(u[k] for k in KINDS)} for u in users.values()),
        key=lambda r: -r["total"])
    totals["total"] = sum(totals[k] for k in KINDS)
    by_tool = sorted(({"name": k, "total": v} for k, v in tools.items()), key=lambda r: (-r["total"], r["name"]))

    for d, n in (await db.execute(select(func.date(RunRecord.created_at), func.count()).where(
            RunRecord.org_id == org_id, RunRecord.created_at >= since
    ).group_by(func.date(RunRecord.created_at)))).all():
        days[str(d)] = days.get(str(d), 0) + n
    by_day = sorted(({"day": k, "total": v} for k, v in days.items()), key=lambda r: r["day"])

    # What those calls COST the team on treg's own keys — read from the ledger (the authority on money)
    # rather than from the audit rows, which are fire-and-forget and may be incomplete. One aggregate.
    spend = await ledger.spend_since(db, org_id, since)
    return {"totals": totals, "by_user": by_user, "by_tool": by_tool, "by_day": by_day, "spend": spend}


class OrgPatchIn(BaseModel):
    name: str | None = None
    slug: str | None = None


class OrgSettingsIn(BaseModel):
    daily_cap_micro: int | None = None
    # The daily spend limit every member and agent gets (not owners or admins). Setting it, or
    # null to clear it, also clears each member's and agent's own figure: it applies to all.
    member_daily_spend_cap_micro: int | None = None
    platform_overflow: bool | None = None  # False = opt out of the overflow relay
    archive: bool | None = None  # False = opt out of the archive (archive.md, "Opting out")
    own_key_fallback: bool | None = None  # False = never send a failed own-key call on treg's key
    budget_dims: list[str] | None = None
    primary_dim: str | None = None
    # Hosts an end user's connect link may send them back to (exact host names, https only).
    connect_return_hosts: list[str] | None = None
    # What every end user gets per UTC day, unless their own limits say otherwise. null = no limit.
    end_user_daily_cap_micro: int | None = Field(default=None, ge=0)
    end_user_calls_per_day: int | None = Field(default=None, ge=0, le=2**31 - 1)
    # The platforms end users may connect, from the ones treg allows the team
    # (`end_user_providers_allowed`).
    end_user_providers: list[str] | None = None


class TagBudgetIn(BaseModel):
    daily_cap_micro: int | None = None
    monthly_cap_micro: int | None = None
    calls_per_day: int | None = None
    status: str | None = None
    note: str | None = None


def _tag_budget_view(row: TagBudget) -> dict:
    return {"dim": row.dim, "val": row.val, "is_default": row.val == TAG_DEFAULT,
            "daily_cap_micro": row.daily_cap_micro,
            "monthly_cap_micro": row.monthly_cap_micro, "calls_per_day": row.calls_per_day,
            "status": row.status, "note": row.note,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None}


class ProjectIn(BaseModel):
    name: str


def _project_view(p: Project, tool_count: int | None = None) -> dict:
    out = {"id": p.id, "name": p.name, "slug": p.slug, "created_by": p.created_by,
           "created_at": p.created_at}
    if tool_count is not None:
        out["tool_count"] = tool_count
    return out


async def _resolve_project(ref: str | int | None, org_id: int, db: AsyncSession) -> Project | None:
    """A project by slug or id, scoped to the org (404 across orgs). None/'' = org-wide."""
    if ref is None or ref == "":
        return None
    q = select(Project).where(Project.org_id == org_id)
    if isinstance(ref, int) or (isinstance(ref, str) and str(ref).isdigit()):
        q = q.where(Project.id == int(ref))
    else:
        q = q.where(Project.slug == _slugify(str(ref)))
    project = (await db.execute(q)).scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail=f"no project {ref!r} in this team")
    return project


PROXY_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")


class DenyRuleIn(BaseModel):
    host: str = ""  # a bare netloc or a full URL (we take its host)
    path_prefix: str = ""
    method: str = ""
    user_id: int | None = None  # None = the whole org; set = only that member/agent
    project_id: int | None = None  # None = any tool; set = only calls through that project's tools
    note: str = ""


def _deny_view(r: DenyRule) -> dict:
    return {"id": r.id, "host": r.host, "path_prefix": r.path_prefix, "method": r.method,
            "user_id": r.user_id, "scope": "org" if r.user_id is None else "member",
            "project_id": r.project_id,
            "verdict": r.verdict, "note": r.note, "created_by": r.created_by,
            "created_at": r.created_at}


_SIGNUP_HTTP_ERRORS = {
    "blocked_domain": (403, "this address cannot be used to sign in"),  # same words: leaks no list
    "slug_conflict": (409, "could not allocate a unique org slug — retry"),
    "reserved_name": (422, "this team name is reserved: it reads as treg itself, as official, or as a "
                           "catalog provider or platform. Choose another name."),
}


def _owned_team_limit_error() -> HTTPException:
    return HTTPException(status_code=403, detail=(
        f"You can own at most {teams.MAX_OWNED_TEAMS} teams. "
        "Delete a team or transfer ownership before creating or owning another."
    ))


def _signup_http_error(exc: signup_use_cases.SignupError) -> HTTPException:
    status_code, detail = _SIGNUP_HTTP_ERRORS[exc.kind]
    return HTTPException(status_code=status_code, detail=detail)


app = APIRouter()
signup_router = app


@app.post("/orgs")
async def create_org(
    body: OrgIn, request: Request, response: Response,
    user: User = Depends(require_identity),
    treg_session: str = Cookie(default=""),
    x_treg_token: str = Header(default=""),
) -> dict:
    if not x_treg_token and (identity_session.read_session_claims(treg_session) or {}).get("sso_org_id") is not None:
        raise HTTPException(403, "sign in normally to create another team")
    require_managed_cli(request, team_change=True)
    try:
        result = await signup_use_cases.create_org(
            user=user,
            name=body.name,
            ad_cookie=request.cookies.get("treg_ad") or "",
            utm_cookie=request.cookies.get("treg_utm") or "",
            referral_cookie=request.cookies.get(REFERRAL_COOKIE) or "",
            affiliate_cookie=_take_affiliate_click(request),
            ref_code=body.ref or _take_partner_code(request), client_country=_client_country(request),
        )
        response.headers["Cache-Control"] = "no-store"
        _forget_affiliate(response)
        return result
    except signup_use_cases.SignupError as exc:
        raise _signup_http_error(exc) from exc
    except teams.OwnedTeamLimitReached as exc:
        raise _owned_team_limit_error() from exc


app = APIRouter()
org_entry_router = app


async def _visible_orgs(user_id: int, x_treg_token: str, x_treg_org: str, treg_session: str,
                        db: AsyncSession) -> list[dict]:
    """The caller's memberships, narrowed to its one team when it signed in through that team's SSO."""
    orgs = await teams.list_user_orgs(user_id=user_id, x_treg_token=x_treg_token, x_treg_org=x_treg_org, db=db)
    sso_org_id = ((identity_session.read_identity_claims(x_treg_token) or {}).get("sso_org_id")
                  if x_treg_token else (identity_session.read_session_claims(treg_session) or {}).get("sso_org_id"))
    return orgs if sso_org_id is None else [org for org in orgs if org["org_id"] == sso_org_id]


@app.get("/orgs")
async def list_orgs(
    user: User = Depends(require_identity),
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> list[dict]:
    orgs = await _visible_orgs(user.id, x_treg_token, x_treg_org, treg_session, db)
    for o in orgs:  # the team's picture as a URL (None = initials); the key stays internal
        o["avatar_url"] = images.public_url(o.pop("avatar_key", None))
    return orgs


@app.get("/home")
async def home(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Bare `treg` in one round trip. A member (an agent key included) answers in full; a signed-in
    user whose team does not resolve (none created or chosen yet, or one they have left) answers
    with `team: null`; every other refusal (an invalid token, a suspended account or team, SSO) is
    refused as everywhere else, so the CLI can say which."""
    try:
        caller = await require_member(request, x_treg_token, x_treg_org, treg_session, db)
        user = caller.user
    except NoTeam:
        caller, user = None, await require_identity(request, x_treg_token, x_treg_org, treg_session, db)
    count = len(await _visible_orgs(user.id, x_treg_token, x_treg_org, treg_session, db))
    return await home_app.summary(db, user.email, caller, teams=count)


@view.renders(home)
async def _home_view(answer: view.Answer) -> str:
    """Bare `treg` after the CLI's own `treg:` and `registry:` lines."""
    status = answer.status
    if status == 200:
        state = answer.object()
    elif status in (401, 403):
        state = (account_views.credential_refused(status, answer.object()) if view.credentials_sent(answer.request)
                 else {"account": None})
    elif status >= 500:
        state = {"registry_error": f"HTTP {status} from /home"}
    else:
        state = {"unavailable": f"HTTP {status} from /home is not a treg answer"}
    return toon.printed(*account_views.home(state))


app = APIRouter()
invite_entry_router = app


@app.post("/orgs/{org_id}/invites")
async def create_invite(
    org_id: int, body: InviteIn, request: Request,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    _require_admin_of(org_id, caller)
    if body.role not in ("viewer", "member", "admin"):
        raise HTTPException(status_code=422, detail="role must be 'viewer', 'member', or 'admin'")
    # Role assignment is owner-only (see set_member_role); the invite door must honour the same
    # boundary or an admin could mint fellow admins that they can't otherwise create.
    if body.role == "admin" and caller.role != "owner":
        raise HTTPException(status_code=403, detail="only an owner can invite an admin")
    email = _norm_email(body.email)
    # An email already in the org can't accept a new invite (accept would 409) — reject the dead-end up front.
    existing_user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if existing_user is not None:
        m = (await db.execute(select(Membership).where(
            Membership.user_id == existing_user.id, Membership.org_id == org_id
        ))).scalar_one_or_none()
        if m is not None:
            raise HTTPException(status_code=409, detail="that email is already a member of this org")
    # Supersede any prior pending invite for this email so there's exactly one live code per invitee.
    for prior in (await db.execute(select(Invite).where(
        Invite.org_id == org_id, Invite.email == email, Invite.status == "pending"
    ))).scalars().all():
        await db.delete(prior)
    days = max(1, min(body.expires_days, 3650))  # clamp BOTH ends — a huge value overflows datetime → 500
    expires_at = _utcnow_naive() + timedelta(days=days)
    tool_access = _normalize_tool_access(body.tool_access, await _known_access_names(org_id, db))
    project_access = await _normalize_project_access(body.project_access, org_id, db)
    if body.landing is not None and not _LANDING_RE.match(body.landing):
        raise HTTPException(status_code=422, detail="landing must be a detail path like /app/skills/<name>")
    code = crypto.new_token()
    # A second secret for the email link only, never returned here. Neither it nor `code` signs anyone
    # in; /auth/invite-signin only prefills the invitee's address on the login page.
    email_token = crypto.new_token()
    invite = Invite(
        org_id=org_id, email=email, role=body.role,
        code_hash=crypto.hash_token(code), email_token_hash=crypto.hash_token(email_token),
        invited_by=caller.email, expires_at=expires_at,
        tool_access=tool_access, project_access=project_access,
        local_run_enabled=body.local_run_enabled, landing=body.landing,
    )
    db.add(invite)
    await db.commit()
    org = await db.get(Org, org_id)  # for the invite email's team name
    if not email.endswith("@" + demo_seed.DEMO_DOMAIN):  # don't email the onboarding's fake teammate domain
        shared = ""  # share-born invite → the email leads with what was shared
        if body.landing:
            kind, _, name = body.landing.removeprefix("/app/").partition("/")
            shared = f'the {"skill" if kind == "skills" else "tool"} “{name}”'
        await email_sender.send_invite(  # best-effort; the code is also returned for out-of-band relay
            email, caller.email, (org.name if org else email), body.role, code, email_token,
            expires_at.isoformat(), link_base=trusted_public_base(request), shared=shared,
        )
    return {"code": code, "email": email, "role": body.role, "org_id": org_id,
            "expires_at": expires_at.isoformat()}  # email_token deliberately NOT returned (inbox-only)


@app.post("/invites/accept")
async def accept_invite(
    body: AcceptIn, request: Request, response: Response, user: User = Depends(require_person),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Join a team with an invite code, signed in as the invited email.

    The code is also returned to the admin who created the invite, so it only names the invite; it
    never proves who the caller is. The caller's own sign-in (email code, GitHub or Google) proves
    the email, exactly as on `POST /invites/{id}/accept`. A key pinned to one team cannot accept."""
    require_managed_cli(request, team_change=True)
    invite = (
        await db.execute(select(Invite).where(Invite.code_hash == crypto.hash_token(body.code)))
    ).scalar_one_or_none()
    if body.email and _norm_email(body.email) != user.email:
        raise HTTPException(status_code=403, detail="this invite is for a different email")
    return await _join_invited_team(db, response, invite, user)


async def _join_invited_team(
    db: AsyncSession, response: Response, invite: Invite | None, user: User,
) -> dict:
    if invite is None or invite.status != "pending":
        raise HTTPException(status_code=404, detail="invalid or already-used invite")
    if invite.email != user.email:
        raise HTTPException(status_code=403, detail="this invite is for a different email")
    if invite.expires_at is not None and _as_naive(invite.expires_at) < _utcnow_naive():
        raise HTTPException(status_code=410, detail="invite expired")
    org = await db.get(Org, invite.org_id)
    if org is not None and org.suspended:  # don't let anyone join a platform-locked org
        raise HTTPException(status_code=403, detail="org suspended")
    existing = (
        await db.execute(
            select(Membership).where(Membership.user_id == user.id, Membership.org_id == invite.org_id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="already a member of this org")
    membership = Membership(
        user_id=user.id, org_id=invite.org_id, role=invite.role, token_hash="",
        tool_access=invite.tool_access, project_access=invite.project_access,
        local_run_enabled=invite.local_run_enabled,
    )
    db.add(membership)
    await db.flush()
    default = await managed_keys.ensure_default_key(db, membership, user)
    token = identity_session.make_identity(
        user.id, user.token_version, org=org.slug,
        key_generation=default.default_generation if default else None,
        scope=identity_session.TEAM_SCOPE,
    )
    invite.status = "accepted"
    try:
        await db.commit()  # a concurrent double-accept trips uq_membership_user_org — 409, not 500
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="already a member of this org") from exc
    org = await db.get(Org, invite.org_id)
    response.headers["Cache-Control"] = "no-store"
    return {"org": org.slug, "org_id": org.id, "name": org.name, "role": invite.role, "token": token}


@app.get("/invites/mine")
async def my_invites(
    user: User = Depends(require_identity), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    """Every pending invite addressed to MY email — the code-free door. Proving my email (via any
    login method) is enough to see these; the invite code becomes a shortcut, not a requirement."""
    rows = (
        await db.execute(select(Invite).where(Invite.email == user.email, Invite.status == "pending")
                         .order_by(Invite.created_at.desc(), Invite.id.desc()))  # stable newest-first order
    ).scalars().all()
    now = _utcnow_naive()
    orgs = {  # batch the org lookup, not one db.get per invite
        o.id: o for o in (await db.execute(
            select(Org).where(Org.id.in_([inv.org_id for inv in rows]))
        )).scalars().all()
    }
    out = []
    for inv in rows:
        if inv.expires_at is not None and _as_naive(inv.expires_at) < now:
            continue
        org = orgs.get(inv.org_id)
        if org is None or org.suspended:  # a platform-locked org isn't joinable — don't surface it
            continue
        out.append({
            "id": inv.id, "org": org.slug, "org_id": org.id, "name": org.name, "role": inv.role,
            "invited_by": inv.invited_by, "landing": inv.landing,
            "expires_at": inv.expires_at.isoformat() if inv.expires_at else None,
            "created_at": inv.created_at.isoformat() if inv.created_at else None,
        })
    return out


def _validate_tag_pair(key: str, value: str, *, where: str = "tag") -> tuple[str, str]:
    try:
        return budget_policy._validate_tag_pair(key, value, where=where)
    except budget_policy.BudgetPolicyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


async def _tag_budget(
    db: AsyncSession, org_id: int, dim: str, val: str, create: bool = False,
) -> TagBudget | None:
    try:
        result = await budget_policy._tag_budget(db, org_id, dim, val, create=create)
    except budget_policy.BudgetPolicyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    if result.created:
        await db.commit()
    return result.row


app = APIRouter()
invite_management_router = app


@app.post("/invites/{invite_id}/accept")
async def accept_my_invite(
    invite_id: int, request: Request, response: Response, user: User = Depends(require_person),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Accept an invite addressed to my already-proven email by its id (the dashboard's list)."""
    require_managed_cli(request, team_change=True)
    return await _join_invited_team(db, response, await db.get(Invite, invite_id), user)


@app.get("/orgs/{org_id}/invites")
async def list_invites(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    _require_admin_of(org_id, caller)
    await health.gc_expired_invites(db, org_id)  # purge dead codes so the list shows only live ones
    await db.commit()
    rows = (
        await db.execute(select(Invite).where(Invite.org_id == org_id, Invite.status == "pending"))
    ).scalars().all()
    return [
        {
            "id": i.id, "email": i.email, "role": i.role, "invited_by": i.invited_by,
            "expires_at": i.expires_at.isoformat() if i.expires_at else None,
            "created_at": i.created_at.isoformat(),
        }
        for i in rows
    ]


@app.delete("/orgs/{org_id}/invites/{invite_id}")
async def revoke_invite(
    org_id: int, invite_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> dict:
    _require_admin_of(org_id, caller)
    invite = await db.get(Invite, invite_id)
    if invite is None or invite.org_id != org_id or invite.status != "pending":
        raise HTTPException(status_code=404, detail="invite not found")  # can't "revoke" an accepted/consumed one
    await db.delete(invite)  # the code can no longer be accepted
    await db.commit()
    return {"revoked_invite": invite_id}


app = APIRouter()
member_list_router = app


@app.get("/orgs/{org_id}/members")
async def list_members(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    _require_admin_of(org_id, caller)
    memberships = (await db.execute(select(Membership).where(Membership.org_id == org_id))).scalars().all()
    users = {  # batch the user lookup, not one db.get per member
        u.id: u for u in (await db.execute(
            select(User).where(User.id.in_([m.user_id for m in memberships]))
        )).scalars().all()
    }
    used = await _used_today_by_user(db, org_id)  # one grouped query, not N+1
    spend = await _member_spend_view(db, caller.org, memberships)
    out: list[dict] = []
    for m in memberships:
        user = users.get(m.user_id)
        if user is not None:
            out.append({"user_id": user.id, "email": user.email, "role": m.role,
                        "daily_call_cap": m.daily_call_cap, "used_today": used.get(user.email, 0),
                        **spend[m.id],
                        "tool_access": m.tool_access, "project_access": m.project_access,
                        "local_run_enabled": m.local_run_enabled,
                        # so the dashboard can separate people from machines in one roster —
                        # agents carry their short name + owner, so the UI never shows the raw
                        # machine address and can group each agent under its creator
                        "is_agent": _is_agent_email(user.email),
                        "name": (_agent_name(caller.org, user.email)
                                 if _is_agent_email(user.email) else None),
                        "created_by": m.created_by,
                        "avatar_url": images.public_url(user.avatar_key)})
    return out


@app.get("/orgs/{org_id}/admins")
async def list_admins(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    """The people who can add funds, for a member whose team ran out: owner and admin emails only.
    The full roster stays admin-only."""
    if caller.org_id != org_id:
        raise HTTPException(status_code=403, detail="this org's token is required")
    rows = (await db.execute(
        select(User.email, Membership.role).join(Membership, Membership.user_id == User.id)
        .where(Membership.org_id == org_id, Membership.role.in_(("owner", "admin")))
    )).all()
    people = [(email, role) for email, role in rows if not _is_agent_email(email)]
    return [{"email": email, "role": role}
            for email, role in sorted(people, key=lambda p: (p[1] != "owner", p[0]))]


app = APIRouter()
member_management_router = app


@app.patch("/orgs/{org_id}/members/{user_id}/cap")
async def set_member_cap(
    org_id: int, user_id: int, body: CapIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Set a member's per-user daily usage cap (admin/owner). `-1` = unlimited; any other negative is
    rejected. Separate from role (owner-only) — capping is a management action, not a privilege change."""
    _require_admin_of(org_id, caller)
    if body.daily_call_cap < -1:
        raise HTTPException(status_code=422, detail="daily_call_cap must be -1 (unlimited) or >= 0")
    membership = (await db.execute(
        select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
    )).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="not a member of this org")
    if body.daily_call_cap >= 0 and membership.daily_call_cap < 0:
        # Unlimited members are not counted on the call path; give the counter today's journal so a
        # cap set mid-day starts from what they already used, not from zero.
        user = await db.get(User, user_id)
        await usage_policy.seed_counter(db, membership, user.email if user else "")
    membership.daily_call_cap = body.daily_call_cap
    await db.commit()
    return {"user_id": user_id, "org_id": org_id, "daily_call_cap": body.daily_call_cap}


@app.patch("/orgs/{org_id}/members/{user_id}/spend-cap")
async def set_member_spend_cap(
    org_id: int, user_id: int, body: SpendCapIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Set one member's daily spend limit on treg's keys (admin/owner), in micro-USD. `null` follows
    the team default, `-1` is no limit, 0 or more is this member's own limit."""
    _require_admin_of(org_id, caller)
    _check_spend_cap(body.daily_spend_cap_micro, "daily_spend_cap_micro", allow_none_limit=True)
    membership = (await db.execute(
        select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
    )).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="not a member of this org")
    membership.daily_spend_cap_micro = body.daily_spend_cap_micro
    await db.commit()
    return {"user_id": user_id, "org_id": org_id,
            **(await _member_spend_view(db, caller.org, [membership]))[membership.id]}


@app.patch("/orgs/{org_id}/members/{user_id}/access")
async def set_member_access(
    org_id: int, user_id: int, body: AccessIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Set which tools a member may call/run (`tool_access`: None = all, else the allowed names) and
    whether they may run locally (`local_run_enabled`). Admin/owner only; an owner can't be restricted."""
    _require_admin_of(org_id, caller)
    membership = (await db.execute(
        select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
    )).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="not a member of this org")
    if membership.role == "owner":
        raise HTTPException(status_code=403, detail="an owner always has full access; it can't be restricted")
    membership.tool_access = _normalize_tool_access(body.tool_access, await _known_access_names(org_id, db))
    # Only touch the project scope when the caller actually SENT the field. Without this, any client
    # that PATCHes just tool_access or local_run_enabled (the dashboard's local-run toggle does exactly
    # that) would silently clear the member's project scoping, because the field defaults to None.
    if "project_access" in body.model_fields_set:
        membership.project_access = await _normalize_project_access(body.project_access, org_id, db)
    membership.local_run_enabled = body.local_run_enabled
    await db.commit()
    return {"user_id": user_id, "org_id": org_id, "tool_access": membership.tool_access,
            "project_access": membership.project_access,
            "local_run_enabled": membership.local_run_enabled}


@app.get("/usage/me")
async def my_usage(
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """The caller's own usage today + cap for the active org — so a member sees 'used / cap' without
    admin access. `cap` is -1 when unlimited. Counted as the members list counts it."""
    used = await _used_today_by_user(db, caller.org_id)
    spend_cap = budget_policy.member_daily_spend_cap(caller.membership, caller.org)
    spent = (await ledger.member_spent_since(db, caller.membership.id, usage_policy._day_start_utc())
             if spend_cap is not None else 0)
    return {"org": caller.org.slug, "used_today": used.get(caller.email, 0),
            "cap": caller.membership.daily_call_cap,
            "daily_spend_cap_micro": spend_cap, "spent_today_micro": spent}


@app.delete("/orgs/{org_id}/members/{user_id}")
async def remove_member(
    org_id: int, user_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> dict:
    _require_admin_of(org_id, caller)
    membership = (
        await db.execute(
            select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
        )
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="not a member of this org")
    if membership.role == "owner":  # only an owner manages owners; an admin cannot remove one
        raise HTTPException(status_code=403, detail="owners cannot be removed")
    await enterprise_sso.block_removed_member(db, org_id, user_id, caller.user.id)
    await teams.delete_membership(db, membership, actor_email=caller.email)
    await db.commit()
    return {"removed": user_id}


@app.patch("/orgs/{org_id}/members/{user_id}")
async def set_member_role(
    org_id: int, user_id: int, body: RoleIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    _require_owner_of(org_id, caller)  # only an owner changes roles (incl. transferring ownership)
    if body.role not in ROLE_RANK:
        raise HTTPException(status_code=422, detail=f"role must be one of {sorted(ROLE_RANK)}")
    membership = (
        await db.execute(
            select(Membership).where(Membership.org_id == org_id, Membership.user_id == user_id)
        )
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="not a member of this org")
    if body.role == "owner":
        # Owners short-circuit `_tool_allowed` and `_require_local_run`, so an owner machine identity
        # would silently bypass the tool ACL and the local-run gate placed on it.
        target = await db.get(User, user_id)
        if target is not None and _is_machine_email(target.email):
            raise HTTPException(status_code=422, detail="a machine identity cannot be an owner")
    if body.role == "owner" and membership.role != "owner":
        try:
            await teams.require_owned_team_slot(db, user_id)
        except teams.OwnedTeamLimitReached as exc:
            raise _owned_team_limit_error() from exc
    if membership.role == "owner" and body.role != "owner" and await _count_owners(org_id, db) <= 1:
        raise HTTPException(status_code=409, detail="cannot demote the last owner — promote another owner first")
    await enterprise_sso.record_role_change(db, org_id, actor=caller.user.id,
        subject=user_id, from_role=membership.role, to_role=body.role)
    membership.role = body.role
    await db.commit()
    return {"user_id": user_id, "role": body.role, "org_id": org_id}


@app.post("/orgs/{org_id}/leave")
async def leave_org(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> dict:
    if caller.org_id != org_id:  # token is org-scoped: you leave the org whose token you present
        raise HTTPException(status_code=403, detail="use this org's token to leave it")
    if caller.role == "owner" and await _count_owners(org_id, db) <= 1:
        raise HTTPException(status_code=409, detail="you are the last owner — transfer ownership or delete the org")
    await teams.delete_membership(db, caller.membership, actor_email=caller.email)
    await db.commit()
    return {"left_org": org_id}


@app.delete("/orgs/{org_id}")
async def delete_org(
    org_id: int, confirm: str = Query(..., min_length=1),
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a team and everything in it (owner only). `?confirm=<slug>` must match.

    The confirmation is REQUIRED by the API, not just collected by the clients that already ask for
    it. This route is irreversible and sits one path segment above every other org route, so any
    client that normalizes `..` turns `DELETE /orgs/{id}/<anything>/..` into this call — that is how
    `treg org unpin ..` deleted a team during testing. A request arriving without the slug it is
    about to destroy is not a request anyone meant to send."""
    _require_owner_of(org_id, caller)
    org = await db.get(Org, org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="org not found")
    if confirm != org.slug:
        raise HTTPException(status_code=422, detail=(
            f"to delete this team, confirm with its slug: ?confirm={org.slug}"))
    from ..models import EnterpriseSSO
    sso = await db.get(EnterpriseSSO, org_id)
    if sso is not None and sso.stripe_subscription_id and sso.subscription_status not in {"canceled", "incomplete_expired"}:
        raise HTTPException(status_code=409, detail="cancel the SSO subscription in Billing before deleting this team")
    if sso is not None and sso.workos_org_id and sso.workos_cleanup_completed_at is None:
        raise HTTPException(status_code=409, detail="wait for SSO setup cleanup before deleting this team")
    # The team's archived answers go with it (archive.md, "Opting out"). The opt-out is set and
    # committed first, so nothing new of the team's is recorded from here on; the object phase
    # then runs on its own short sessions after this one has let go of its connection, and a
    # failure there keeps the team (opted out), so the owner simply tries again.
    if org.archive_opt_out_at is None:
        org.archive_opt_out_at = _utcnow_naive()
    await db.commit()
    await archive_erasure.erase_org(org_id)
    await teams.cascade_delete_org(org, db)
    await db.commit()
    return {"deleted_org": org_id}


# Machine identities (the publishable demo token, and agents) are both Users on an UNROUTABLE
# domain, which is what makes them machines rather than people: no login door can ever resolve one
# (guarded in `_find_or_create_user`) and neither may act as a USER (guarded in `require_identity`).
# Everything else they inherit from Membership for free.
# NOTE: "agent" here is an IDENTITY — a coding agent / automation that calls treg. It is NOT the
# skill-directory table in `agents.py` (which answers "where does each coding agent keep its skills").
# The words collide, the concepts don't; kept apart deliberately.


def _public_demo_email(org: Org) -> str:
    return f"pub-{org.slug}@{PUBLIC_DEMO_DOMAIN}"


def _agent_email(org: Org, name: str) -> str:
    """Org-SCOPED on purpose: two orgs must each be able to own an agent called `deploy` without
    sharing one User row (`User.email` is unique). Sharing would mean a superadmin suspending or
    deleting one tenant's agent silently killed the other tenant's too."""
    return f"agent-{org.slug}-{_slugify(name)}@{AGENT_DOMAIN}"


def _agent_name(org: Org, email: str) -> str:
    """The friendly name back out of the address (the name isn't stored — the address IS the id)."""
    local = email.split("@", 1)[0]
    for slug in (org.slug, org.previous_slug):  # agents minted before a rename carry the old slug
        prefix = f"agent-{slug}-"
        if slug and local.startswith(prefix):
            return local[len(prefix):]
    return local


app = APIRouter()
machine_identity_router = app


@app.post("/orgs/{org_id}/public-token")
async def create_public_token(
    org_id: int, response: Response, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Mint (or ROTATE) the org's publishable token: flips the org to `public_demo` and returns a
    viewer-role token bound to a dedicated can't-log-in identity. Safe to print on a web page:
    the lockdown in require_member/require_identity limits it to /call + reads, /call is per-IP
    rate-limited, and calling this endpoint again replaces the token (instant revocation of the
    old one). Owner-only — publishing a credential is an org-level decision."""
    _require_owner_of(org_id, caller)
    org = caller.org
    email = _public_demo_email(org)
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, demo=True)  # demo: excluded from stats; the domain can't receive mail
        db.add(user)
        await db.flush()
    token = crypto.new_token()
    membership = (await db.execute(select(Membership).where(
        Membership.user_id == user.id, Membership.org_id == org_id))).scalar_one_or_none()
    if membership is None:
        membership = Membership(
            user_id=user.id, org_id=org_id, role="viewer", token_hash=crypto.hash_token(token),
        )
        db.add(membership)
        await db.flush()
        await managed_keys.register_membership_token(
            db, membership, user, token, created_by=caller.email, name="Public demo key",
        )
    else:
        await managed_keys.replace_membership_token(
            db, membership, user, token, actor_email=caller.email, name="Public demo key",
        )
    org.public_demo = True
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": token, "org": org.slug, "role": "viewer", "email": email,
            "rate_limit": f"{PUBLIC_DEMO_RATE_MAX} calls per {PUBLIC_DEMO_RATE_WINDOW_S}s per IP",
            "note": "this token can only call this org's tools and read — safe to publish; POST again to rotate"}


@app.delete("/orgs/{org_id}/public-token")
async def delete_public_token(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> dict:
    """Revoke the publishable token and lift the org's public_demo lockdown."""
    _require_owner_of(org_id, caller)
    org = caller.org
    user = (await db.execute(select(User).where(User.email == _public_demo_email(org)))).scalar_one_or_none()
    if user is not None:
        membership = (await db.execute(select(Membership).where(
            Membership.user_id == user.id, Membership.org_id == org_id))).scalar_one_or_none()
        if membership is not None:
            await teams.delete_membership(db, membership, actor_email=caller.email)
    org.public_demo = False
    await db.commit()
    return {"public_token_revoked": True, "org": org.slug}


# An agent is JUST a Membership whose user lives on AGENT_DOMAIN, which is why this needs no new
# table and no migration: it inherits every per-member control already in place — `daily_call_cap`
# (enforced by `_enforce_daily_cap`), `tool_access` (`_require_tool_access`, on the proxy AND both run
# tiers), `local_run_enabled`, and per-identity audit, since `CallRecord.user_email` already stamps
# every call. Giving the agent its own identity is what makes all of that per-agent.
class AgentIn(BaseModel):
    name: str
    role: str = "member"  # never "owner" (see below); "admin" is owner-granted only
    daily_call_cap: int = -1  # -1 = unlimited, mirroring set_member_cap
    daily_spend_cap_micro: int | None = None  # None = the team default, mirroring set_member_spend_cap
    tool_access: list[str] | None = None  # None = every tool, mirroring set_member_access
    project_access: list | None = None  # None = every project; slugs or ids, mirroring set_member_access
    local_run_enabled: bool = True
    # Set by the dashboard's "Scope this agent" promotion: the observed (member, runtime) pair this
    # agent replaces, so the detected roster can drop it while the agent lives.
    promoted_member: str | None = None
    promoted_client: str | None = None
    # Pin this token to one tag value — {"customer": "cust_A"} — for a token that will run on
    # that customer's own machine. The pin then WINS over whatever header the holder sends.
    pinned_tags: dict | None = None


@app.post("/orgs/{org_id}/agents")
async def create_agent(
    org_id: int, body: AgentIn, response: Response,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Mint (or ROTATE) an agent token: a member identity for a machine caller, with its own cap, tool
    ACL and audit trail. Re-POSTing the same name rotates the token — the previous one dies here, the
    same instant-revocation idiom as the public token. Admin+; only an owner may mint an admin agent.

    On a ROTATE, a field the caller did not send is LEFT AS IT IS — a rotate replaces the token, never
    the agent's limits. Reading an absent field as its default would silently widen a scoped agent to
    every tool (`tool_access=None`), to unlimited calls (`daily_call_cap=-1`) and back to local runs
    (`local_run_enabled=True`) — the dashboard's Rotate button sends only {name, role, cap}, so this
    would fire on the ordinary path. Same shape `set_member_access` already uses for `project_access`."""
    _require_admin_of(org_id, caller)
    name = (body.name or "").strip()
    if not name or not _slugify(name):
        raise HTTPException(status_code=422, detail="name is required")
    if body.role not in ROLE_RANK:
        raise HTTPException(status_code=422, detail=f"role must be one of {sorted(ROLE_RANK)}")
    if body.role == "owner":
        raise HTTPException(status_code=422, detail="an agent cannot be an owner")
    if body.role == "admin" and caller.role != "owner":
        raise HTTPException(status_code=403, detail="only an owner can create an admin agent")
    if body.daily_call_cap < -1:
        raise HTTPException(status_code=422, detail="daily_call_cap must be -1 (unlimited) or >= 0")
    _check_spend_cap(body.daily_spend_cap_micro, "daily_spend_cap_micro", allow_none_limit=True)

    email = _agent_email(caller.org, name)
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email)  # NOT demo=True: unlike the public token, agent traffic counts in usage
        db.add(user)
        await db.flush()
    membership = (await db.execute(select(Membership).where(
        Membership.user_id == user.id, Membership.org_id == org_id))).scalar_one_or_none()
    # A brand-new agent takes the defaults; a rotate keeps whatever it already had unless told otherwise.
    is_new = membership is None
    sent = body.model_fields_set

    def _keep(field: str, current):
        return getattr(body, field) if (is_new or field in sent) else current

    if is_new:
        membership = Membership(user_id=user.id, org_id=org_id, role=body.role,
                                token_hash="", created_by=caller.email)
        db.add(membership)
        await db.flush()
    else:
        membership.role = _keep("role", membership.role)
    membership.daily_call_cap = _keep("daily_call_cap", membership.daily_call_cap)
    membership.daily_spend_cap_micro = _keep("daily_spend_cap_micro", membership.daily_spend_cap_micro)
    if is_new or "tool_access" in sent:  # only re-validate what the caller actually sent
        membership.tool_access = _normalize_tool_access(
            body.tool_access, await _known_access_names(org_id, db))
    if is_new or "project_access" in sent:
        membership.project_access = await _normalize_project_access(body.project_access, org_id, db)
    if is_new or "promoted_member" in sent or "promoted_client" in sent:
        member = _norm_email(body.promoted_member or "")
        client = _norm_client(body.promoted_client or "")
        membership.promoted_from = f"{member}|{client}" if member and client else ""
    membership.local_run_enabled = _keep("local_run_enabled", membership.local_run_enabled)
    pins = _keep("pinned_tags", membership.pinned_tags)
    if pins:
        if len(pins) > _META_MAX_KEYS:
            raise HTTPException(status_code=422, detail=(
                f"a token may be pinned to at most {_META_MAX_KEYS} tags"))
        # Same validation the header path applies. A pin is written straight into the tag bag by
        # `_parse_call_meta`, so an unvalidated one would reach the idempotency scope and the money
        # rows without ever passing the parser.
        pins = dict(_validate_tag_pair(k, v) for k, v in pins.items())
    membership.pinned_tags = pins or None
    enterprise = await db.get(EnterpriseSSO, org_id)
    try:
        token, key = await managed_keys.rotate_agent_key(
            db, membership, user, actor_email=caller.email,
            sso_org_id=org_id if enterprise is not None and enterprise.enforced else None,
        )
        await db.commit()
    except (managed_keys.RotationConflict, IntegrityError) as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="another rotation already replaced this agent key") from exc
    response.headers["Cache-Control"] = "no-store"
    return {"token": token, "name": name, "email": email, "org": caller.org.slug, "user_id": user.id,
            "api_key_id": key.id,
            "role": membership.role, "daily_call_cap": membership.daily_call_cap,
            "daily_spend_cap_micro": membership.daily_spend_cap_micro,
            "tool_access": membership.tool_access, "project_access": membership.project_access,
            "local_run_enabled": membership.local_run_enabled,
            "pinned_tags": membership.pinned_tags,
            "note": "save this token now — it is shown once; POST the same name again to rotate it"}


@app.get("/orgs/{org_id}/agents")
async def list_agents(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    """Every agent identity in the org, with its limits and today's usage. Never the token."""
    _require_admin_of(org_id, caller)
    memberships = (await db.execute(select(Membership).where(Membership.org_id == org_id))).scalars().all()
    users = {u.id: u for u in (await db.execute(
        select(User).where(User.id.in_([m.user_id for m in memberships]))
    )).scalars().all()}
    used = await _used_today_by_user(db, org_id)
    agent_emails = [u.email for u in users.values() if _is_agent_email(u.email)]
    # The roster shows lifetime identity history. The setup card polls the separate connection
    # endpoint for its newly issued key, so a rotation cannot inherit an old key's check-in.
    # One EXISTS per agent: a DISTINCT over (org_id, user_email) reads every call each agent ever
    # made, because Postgres before 18 cannot skip-scan to the next email.
    seen = set((await db.execute(
        select(User.email).where(User.email.in_(agent_emails), select(CallRecord.id).where(
            CallRecord.org_id == org_id, CallRecord.user_email == User.email).exists())
    )).scalars().all()) if agent_emails else set()
    out: list[dict] = []
    for m in memberships:
        user = users.get(m.user_id)
        if user is None or not _is_agent_email(user.email):
            continue
        out.append({"user_id": user.id, "name": _agent_name(caller.org, user.email),
                    "email": user.email, "role": m.role, "daily_call_cap": m.daily_call_cap,
                    "used_today": used.get(user.email, 0), "tool_access": m.tool_access,
                    "project_access": m.project_access,  # the dashboard renders this column
                    "local_run_enabled": m.local_run_enabled, "pinned_tags": m.pinned_tags,
                    "created_at": m.created_at,
                    "created_by": m.created_by, "promoted_from": m.promoted_from,
                    "connected": user.email in seen})
    return out


@app.get("/orgs/{org_id}/agents/{user_id}/connection")
async def agent_connection(
    org_id: int, user_id: int, response: Response, api_key_id: int = Query(gt=0),
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Whether this agent's issued key has checked in or made a call. No roster or usage scan."""
    _require_admin_of(org_id, caller)
    email = (await db.execute(
        select(User.email).join(Membership, Membership.user_id == User.id)
        .join(ApiKey, ApiKey.membership_id == Membership.id)
        .where(Membership.org_id == org_id, User.id == user_id,
               ApiKey.id == api_key_id, ApiKey.org_id == org_id,
               ApiKey.kind == managed_keys.AGENT_KIND, ApiKey.state == managed_keys.ACTIVE)
    )).scalar_one_or_none()
    if email is None or not _is_agent_email(email):
        raise HTTPException(status_code=404, detail="unknown active agent key")
    # (org_id, api_key_id, id) already has an index. EXISTS stops at the first matching row and
    # never loads evidence bodies, counts usage, or groups the observed-agent history.
    connected = (await db.execute(select(select(CallRecord.id).where(
        CallRecord.org_id == org_id, CallRecord.api_key_id == api_key_id,
        CallRecord.user_email == email,
    ).exists()))).scalar_one()
    response.headers["Cache-Control"] = "no-store"
    return {"connected": connected}


@app.get("/orgs/{org_id}/first-call")
async def team_first_call(
    org_id: int, response: Response,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Getting started's progress: has an agent reached this team, and which tool did its first
    successful call reach. Each answer is at most one indexed row; no usage scan."""
    if caller.org_id != org_id:
        raise HTTPException(status_code=403, detail="not your org")
    response.headers["Cache-Control"] = "no-store"
    first_call = None
    if caller.org.first_call_at is not None:
        row = (await db.execute(
            select(CallRecord.endpoint_id, CallRecord.tool_name, CallRecord.created_at)
            .where(CallRecord.org_id == org_id, CallRecord.kind == "call",
                   CallRecord.status_code >= 200, CallRecord.status_code < 400)
            .order_by(CallRecord.created_at, CallRecord.id).limit(1)
        )).first()
        # The audit row can be shed under load; first_call_at is not, so it still answers.
        first_call = ({"tool": row.endpoint_id or row.tool_name, "at": row.created_at.isoformat()}
                      if row else {"tool": None, "at": caller.org.first_call_at.isoformat()})
        return {"connected": True, "first_call": first_call}
    # A check-in or any audited call, or this member's Default key presented by a CLI or agent
    # (a browser session never touches it).
    seen = (await db.execute(select(select(CallRecord.id).where(
        CallRecord.org_id == org_id).exists()))).scalar_one()
    if not seen:
        seen = (await db.execute(select(select(ApiKey.id).where(
            ApiKey.org_id == org_id, ApiKey.membership_id == caller.membership.id,
            ApiKey.kind == managed_keys.DEFAULT_KIND, ApiKey.last_used_at.is_not(None),
        ).exists()))).scalar_one()
    return {"connected": seen, "first_call": None}


@app.post("/agents/checkin")
async def agent_checkin(
    request: Request,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """The handshake at the end of the setup instruction: the agent calls in AS ITSELF, proving the
    token landed in the right environment. Audited synchronously (not fire-and-forget) so the
    dashboard's poll sees `connected` flip the moment this returns. Works for any member token —
    for a human it is just a no-op ping."""
    # `callrecord` has no foreign key to `org` (data-model.md): the guard keeps a team's deletion
    # from leaving this row behind.
    if not await team_guard.share_if_there(db, caller.org_id, guard=team_guard.AUDIT_GUARD):
        raise HTTPException(404, "team not found")
    rec = CallRecord(org_id=caller.org_id, user_email=caller.email, tool_name="—",
                     method="CHECKIN", path="agent connected", status_code=200, kind="checkin",
                     client=_client_of(request),
                     api_key_id=caller.api_key.id if caller.api_key else None,
                     api_key_name=caller.api_key.name if caller.api_key else None,
                     api_key_prefix=caller.api_key.safe_prefix if caller.api_key else None)
    db.add(rec)
    await db.commit()
    return {"connected": True, "you": caller.email, "org": caller.org.slug}


@app.get("/orgs/{org_id}/agents/observed")
async def list_observed_agents(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_report_session)
) -> list[dict]:
    """The agents ALREADY running under members' own tokens, discovered from traffic: one row per
    (member, runtime) seen in the last 30 days, e.g. "sam@… / claude-code". The zero-setup half
    of the agents story — nobody mints anything, the roster fills itself from `CallRecord.client`
    (and RunRecord). Self-reported attribution, not authentication, which is why this view only
    informs; scoping one for real = mint it a token ("Scope this agent" in the dashboard).

    Machine identities are excluded — their calls are already attributed to themselves. So is a
    plain terminal (`client` in ('', 'cli')): a roster that lists every human twice teaches nothing.

    Calls come from the daily usage rollup (`application/call_usage.py`), so the window starts at a
    UTC midnight; the roster is empty while the rollup's first backfill runs, and reads the audit
    table itself only where the rollup worker has never run.
    """
    _require_admin_of(org_id, caller)
    now = _utcnow_naive()
    since = now - timedelta(days=30)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # A pair that was PROMOTED — it has its own agent identity now — leaves the detected roster;
    # revoking that agent deletes its membership, which resurfaces the pair automatically.
    promoted = {tuple(m.promoted_from.split("|", 1)) for m in (await db.execute(
        select(Membership).where(Membership.org_id == org_id,
                                 Membership.promoted_from != ""))).scalars().all()}
    tables = [(RunRecord, RunRecord.user_email, RunRecord.created_at, RunRecord.client)]
    seen: list[tuple] = []
    state = await call_usage.cursor(db)
    if state is None:   # the usage rollup worker never ran: read the audit table itself
        tables.append((CallRecord, CallRecord.user_email, CallRecord.created_at, CallRecord.client))
    elif state.caught_up_at is None:
        return []           # the rollup's first backfill is still running
    else:
        since = max(since.replace(hour=0, minute=0, second=0, microsecond=0),
                    datetime.fromisoformat(state.history_from))
        folded: dict[tuple[str, str], list] = {}
        for day, email, _, _, client, n, last_at in await call_usage.rows(db, org_id, since):
            if client in ("", "cli"):
                continue
            cur = folded.setdefault((email, client), [0, last_at, 0])
            cur[0] += n
            cur[1] = max(cur[1], last_at)
            cur[2] += n if day == today.strftime("%Y-%m-%d") else 0
        seen += [(email, client, *v) for (email, client), v in folded.items()]
    for model, email_col, when_col, client_col in tables:
        # One grouped pass per table: the 30-day totals plus today's slice as a conditional sum,
        # so a second identical GROUP BY isn't needed just to get `used_today`.
        q = (select(email_col, client_col, func.count(), func.max(when_col),
                    func.sum(case((when_col >= today, 1), else_=0)))
             .where(model.org_id == org_id, when_col >= since,
                    client_col.not_in(("", "cli")))
             .group_by(email_col, client_col))
        seen += (await db.execute(q)).all()
    rows: dict[tuple[str, str], dict] = {}
    for email, client, count, last_seen, today_count in seen:
        if _is_machine_email(email) or (email, client) in promoted:
            continue
        cur = rows.setdefault((email, client), {"member": email, "client": client,
                                                "calls_30d": 0, "used_today": 0,
                                                "last_seen": last_seen})
        cur["calls_30d"] += count
        cur["used_today"] += today_count
        cur["last_seen"] = max(cur["last_seen"], last_seen)
    return sorted(rows.values(), key=lambda r: (r["member"], r["client"]))


@app.delete("/orgs/{org_id}/agents/{user_id}")
async def revoke_agent(
    org_id: int, user_id: int,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Revoke an agent: delete its membership, which kills its token immediately."""
    _require_admin_of(org_id, caller)
    user = await db.get(User, user_id)
    if user is None or not _is_agent_email(user.email):
        raise HTTPException(status_code=404, detail="unknown agent")
    membership = (await db.execute(select(Membership).where(
        Membership.user_id == user_id, Membership.org_id == org_id))).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    email = user.email  # read before the delete — the row is expired after commit
    await teams.delete_membership(db, membership, actor_email=caller.email)
    await db.flush()
    # The identity is org-scoped, so once its last membership is gone the User row has no purpose.
    if (await db.execute(select(Membership).where(
            Membership.user_id == user_id))).scalars().first() is None:
        await db.delete(user)
    await db.commit()
    return {"revoked": True, "email": email}


app = APIRouter()
org_usage_router = app


@app.get("/orgs/{org_id}/usage")
async def org_usage(
    org_id: int, days: int = 30,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_report_session),
) -> dict:
    """Usage rollups for an org over the last `days` (admin/owner): by user (with a call/local/server
    split), by tool, by day, and totals — counts only, no request/response bodies. Powers the dashboard
    Usage view."""
    _require_admin_of(org_id, caller)
    days = max(1, min(days, 365))
    since = _day_start_utc() - timedelta(days=days - 1)  # inclusive of today + the prior days-1
    out = {"days": days, "since": since.isoformat()}
    state = await call_usage.cursor(db)
    if state is None:
        return {**out, "ready": True, **await _usage_rollup(db, org_id, since, None)}
    out["history_from"] = state.history_from
    if state.caught_up_at is None:
        return {**out, "ready": False}
    since = max(since, datetime.fromisoformat(state.history_from))
    folded = await call_usage.rows(db, org_id, since)
    return {**out, "ready": True, **await _usage_rollup(db, org_id, since, folded)}


@app.get("/orgs/{org_id}/usage/spend")
async def usage_spend(
    org_id: int,
    from_: str | None = Query(default=None, alias="from"), to: str | None = None,
    group: str = "day", key: int | None = None, provider: str | None = None, stack: str = "key",
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """The team's billed spend between two UTC days (`from`..`to`, YYYY-MM-DD; default the last 30
    days), bucketed by day, week or month and stacked by API key or, within one provider, by tool
    (admin/owner). Read only from the daily spend rollup, never the ledger or the audit table, so
    the range starts no earlier than the rollup's `history_from`. `ready` is false, with no
    numbers, until the rollup has caught up once."""
    _require_admin_of(org_id, caller)
    if group not in key_spend.GROUPS:
        raise HTTPException(status_code=422, detail="group is day, week or month")
    if stack not in ("key", "tool"):
        raise HTTPException(status_code=422, detail="stack is key or tool")
    if stack == "tool" and not provider:
        raise HTTPException(status_code=422, detail="stack by tool needs a provider")
    today = _day_start_utc().date()
    try:
        last = min(date.fromisoformat(to) if to else today, today)
        first = date.fromisoformat(from_) if from_ else key_spend.first_day(last, key_spend.WINDOW_DAYS)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="from and to are dates: YYYY-MM-DD") from exc
    if first > last:
        raise HTTPException(status_code=422, detail="from must not be after to")
    state = await key_spend.history(db)
    if not state["ready"]:
        return {"ready": False, "history_from": state["history_from"]}
    first = max(first, date.fromisoformat(state["history_from"]))
    if first > last:   # a range wholly before the history: an empty chart of its last day
        first = last
    report = await key_spend.spend_report(db, org_id, first, last, group=group, key_id=key,
                                          provider=provider or None, stack=stack)
    for option in report["options"]["providers"]:
        known = oauth_providers.get(option["id"])
        option["name"] = known.display_name if known else option["id"]
    return {"ready": True, "history_from": state["history_from"], **report}


@app.get("/orgs/{org_id}/wrapped")
async def org_wrapped(
    org_id: int,
    scope: str = "team",
    caller: Caller = Depends(require_member),
) -> dict:
    """All-time Treg Wrapped telemetry, cited savings, and archetype for an org.

    Non-admin members are strictly forced to `scope=me` (`user_email == caller.email`), even when
    `scope=team` is passed; admins and owners may toggle `team` vs `me`."""
    if caller.org_id != org_id:
        raise HTTPException(status_code=403, detail="not a member of this org")
    if scope not in ("team", "me"):
        raise HTTPException(status_code=422, detail="scope must be team or me")
    effective_scope = scope if _role_at_least(caller.role, "admin") else "me"
    try:
        return await wrapped_app.get_org_wrapped(
            None, caller.org, scope=effective_scope, user_email=caller.email, use_cache=True,
        )
    except wrapped_app.WrappedBusyError as exc:
        raise HTTPException(
            status_code=503,
            detail="wrapped telemetry is busy; retry shortly",
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from None


app = APIRouter()
tag_controls_router = app


@app.get("/orgs/{org_id}/tag-keys")
async def list_tag_keys(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Every tag key this team has actually SENT, plus the ones it may budget on.

    Two different questions that had been given one answer. Reporting works on ANY key — the money
    for an undeclared one is folded in Python — while ENFORCEMENT only works on a declared key,
    because it needs an index. Feeding a reporting picker the declared list hid `feature=` and
    friends from the dashboard even though the API served them fine.
    """
    _require_admin_of(org_id, caller)
    seen = [d for d in await ledger.tag_dims(db, org_id) if _META_KEY_RE.match(d)]
    declared = _budget_dims_of(caller.org)
    return {"seen": sorted(set(seen)), "budgetable": declared,
            "primary": _primary_dim_of(caller)}


@app.get("/orgs/{org_id}/usage/by-tag")
async def usage_by_tag(
    org_id: int, key: str | None = None, days: int = 30,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_report_session),
) -> dict:
    """What each value of one tag consumed — the numbers a reselling builder invoices from.

    MONEY COMES FROM THE LEDGER, never from `CallRecord`. Audit rows are fire-and-forget and the queue
    sheds them under load, which is precisely the traffic a successful builder generates; an invoice
    built on them would under-bill silently and unrecoverably. Call COUNTS come from the audit table,
    where losing a row costs a slightly low count and nothing else.

    `unattributed` is reported explicitly rather than dropped. A builder reconciling this against their
    own ledger has to see the spend they cannot attribute to anyone — silently omitting it is how the
    two sets of books stop agreeing without anybody noticing.
    """
    _require_admin_of(org_id, caller)
    days = max(1, min(days, 365))
    since = _day_start_utc() - timedelta(days=days - 1)
    dim = (key or _primary_dim_of(caller)).strip().lower()

    by_value = await ledger.spend_by_tag(db, org_id, dim, since)
    org_total = (await ledger.spend_since(db, org_id, since))["spend_micro"]
    # Counts come from the tag rows too: `CallRecord` holds only the primary dimension.
    counts = await ledger.calls_by_tag(db, org_id, dim, since)
    rows = [{"value": val, "charged_micro": micro, "charged_usd": ledger.usd(micro),
             "calls": int(counts.get(val, 0))}
            for val, micro in sorted(by_value.items(), key=lambda kv: -kv[1])]
    attributed = sum(by_value.values())
    return {
        "key": dim, "days": days, "since": since.isoformat(),
        "rows": rows,
        # The identity a builder's invoice rests on: these three reconcile against the team's own
        # settled spend for the window, whichever dimension they slice by.
        "attributed_micro": attributed,
        "unattributed_micro": org_total - attributed,
        "total_micro": org_total, "total_usd": ledger.usd(org_total),
    }


@app.patch("/orgs/{org_id}")
async def rename_org(
    org_id: int, body: OrgPatchIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Change the team's display name and/or slug. Admin+.

    The old slug is kept as an alias (`Org.previous_slug`): copied keys, `~/.treg` and MCP pins
    that name it keep working. Stripe metadata and the analytics group key are not rewritten.
    """
    _require_admin_of(org_id, caller)
    if body.name is None and body.slug is None:
        raise HTTPException(status_code=422, detail="send name and/or slug")
    org = caller.org
    old_slug = org.slug
    try:
        await teams.rename_org(db, org, name=body.name, slug=body.slug,
                               reserved=signup_use_cases.reserved_team_names(),
                               allow_reserved=bool(caller.user.is_superadmin))
        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=409 if "taken" in str(e) else 400, detail=str(e)) from e
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="slug is taken") from exc
    analytics.capture(caller.email, "org_renamed", {
        "org_id": org.id, "slug_changed": org.slug != old_slug})
    return {"org_id": org.id, "org": org.slug, "previous_slug": org.previous_slug, "name": org.name}


@app.get("/orgs/{org_id}/settings")
async def get_org_settings(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """The team's spend ceiling and tag configuration. Readable by any member — a limit nobody can see
    is a limit that turns into a support ticket the first time an agent trips it."""
    if caller.org_id != org_id:
        raise HTTPException(status_code=403, detail="not your org")
    org = caller.org
    allowed = [p for p in org.end_user_providers or [] if p not in get_settings().end_user_paused_set]
    return {"daily_cap_micro": _effective_daily_cap(org),  # 0 = no limit
            "daily_cap_set_by_team": int(org.daily_cap_micro or 0) or None,
            "platform_default_micro": get_settings().platform_daily_cap_micro,  # 0 = none
            "member_daily_spend_cap_micro": org.member_daily_spend_cap_micro,  # None = none
            "platform_overflow": not org.platform_overflow_disabled,
            "own_key_fallback": not org.own_key_fallback_disabled,
            # The archive opt-out (archive.md, "Opting out"): the moment the team objected, or None.
            "archive": org.archive_opt_out_at is None,
            "archive_opt_out_at": org.archive_opt_out_at.isoformat() if org.archive_opt_out_at else None,
            "budget_dims": _budget_dims_of(org), "primary_dim": _primary_dim_of(caller),
            "connect_return_hosts": list(org.connect_return_hosts or []),
            "end_user_daily_cap_micro": org.end_user_daily_cap_micro,  # None = no limit
            "end_user_calls_per_day": org.end_user_calls_per_day,
            "end_user_providers_allowed": allowed,
            "end_user_providers": [p for p in allowed if p not in (org.end_user_providers_off or [])]}


@app.patch("/orgs/{org_id}/settings")
async def set_org_settings(
    org_id: int, body: OrgSettingsIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Set the team's own daily spend limit and which tag keys carry budgets. Admin+.

    The limit is the team's own rail, so it moves in either direction: any positive figure, or 0 to
    follow the deployment default (no limit, by default). Nothing is clamped silently — the value
    stored is the value sent.
    """
    _require_admin_of(org_id, caller)
    org = caller.org
    sent = body.model_fields_set
    if "daily_cap_micro" in sent and body.daily_cap_micro is not None:
        if body.daily_cap_micro < 0:
            raise HTTPException(status_code=422, detail="daily_cap_micro must be 0 or more")
        org.daily_cap_micro = body.daily_cap_micro
    if "member_daily_spend_cap_micro" in sent:
        _check_spend_cap(body.member_daily_spend_cap_micro, "member_daily_spend_cap_micro",
                         allow_none_limit=False)
        org.member_daily_spend_cap_micro = body.member_daily_spend_cap_micro
        await budget_policy.reset_member_spend_caps(db, org_id)
    if "platform_overflow" in sent and body.platform_overflow is not None:
        org.platform_overflow_disabled = not body.platform_overflow
    if "own_key_fallback" in sent and body.own_key_fallback is not None:
        org.own_key_fallback_disabled = not body.own_key_fallback
    if "archive" in sent and body.archive is not None:
        if not body.archive and org.archive_opt_out_at is None:
            org.archive_opt_out_at = _utcnow_naive()   # the moment of objection is the record
        elif body.archive:
            org.archive_opt_out_at = None
    if "budget_dims" in sent and body.budget_dims is not None:
        dims = [d.strip().lower() for d in body.budget_dims if d and d.strip()]
        if len(dims) > _MAX_BUDGET_DIMS:
            raise HTTPException(status_code=422, detail=(
                f"at most {_MAX_BUDGET_DIMS} budget dimensions — each one is an indexed lookup on "
                f"every call and a row per distinct value"))
        for d in dims:
            if not _META_KEY_RE.match(d):
                raise HTTPException(status_code=422, detail=f"{d!r} is not a valid tag key")
        org.budget_dims = dims or None
    if "primary_dim" in sent and body.primary_dim:
        if not _META_KEY_RE.match(body.primary_dim):
            raise HTTPException(status_code=422, detail=f"{body.primary_dim!r} is not a valid tag key")
        org.primary_dim = body.primary_dim
    if "connect_return_hosts" in sent:
        try:
            hosts = end_user_rules.valid_return_hosts(body.connect_return_hosts or [])
        except end_user_rules.EndUserRuleError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        org.connect_return_hosts = hosts or None
    if "end_user_daily_cap_micro" in sent:
        org.end_user_daily_cap_micro = body.end_user_daily_cap_micro
    if "end_user_calls_per_day" in sent:
        org.end_user_calls_per_day = body.end_user_calls_per_day
    if "end_user_providers" in sent and body.end_user_providers is not None:
        chosen, allowed = set(body.end_user_providers), set(org.end_user_providers or [])
        if unknown := sorted(chosen - allowed):
            raise HTTPException(status_code=422, detail=(
                f"not available for this team's end users: {', '.join(unknown)}; {end_user_rules.ASK}"))
        # A platform treg paused is not on the form, so a save keeps the team's earlier choice for it.
        unseen = get_settings().end_user_paused_set & set(org.end_user_providers_off or [])
        org.end_user_providers_off = sorted(
            (allowed - chosen - get_settings().end_user_paused_set) | unseen) or None
    await db.commit()
    return await get_org_settings(org_id, caller, db)


@app.get("/orgs/{org_id}/budgets")
async def list_tag_budgets(
    org_id: int, dim: str | None = None,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Every per-tag limit this team has SET — the per-dimension defaults plus the overrides.

    Registry rows are excluded. One is created per distinct value so the cardinality check stays a
    cheap lookup, and listing them made a table of eight rows in which six limited nothing: the
    bookkeeping was being presented as if it were policy.

    Admin+, because a budget names the team's customers.
    """
    _require_admin_of(org_id, caller)
    q = select(TagBudget).where(TagBudget.org_id == org_id, TagBudget.auto.is_(False))
    if dim:
        q = q.where(TagBudget.dim == dim)
    rows = (await db.execute(q.order_by(TagBudget.dim, TagBudget.val))).scalars().all()
    # Defaults first within each dimension — they are what everything else is an exception to.
    rows.sort(key=lambda r: (r.dim, r.val != TAG_DEFAULT, r.val))
    return [_tag_budget_view(r) for r in rows]


@app.put("/orgs/{org_id}/budgets/{dim}")
async def set_tag_default(
    org_id: int, dim: str, body: TagBudgetIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Set the DEFAULT limit for a whole dimension — what every value inherits without an override.

    Unlimited until this is set: a team that never calls it behaves exactly as before. Changing it
    takes effect on the next call for everyone without an override, since resolution happens per
    call — so lowering a default is a live change across the whole customer base.
    """
    return await set_tag_budget(org_id, dim, TAG_DEFAULT, body, caller, db)


@app.put("/orgs/{org_id}/budgets/{dim}/{val}")
async def set_tag_budget(
    org_id: int, dim: str, val: str, body: TagBudgetIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Set (or update) one limit — `PUT /orgs/1/budgets/customer/cust_8123 {"daily_cap_micro": 5000000}`.

    An UPSERT that leaves unsent fields alone, the same `model_fields_set` shape `create_agent` uses:
    a PUT that only flips `status` must not silently wipe the caps someone set last week.
    """
    _require_admin_of(org_id, caller)
    if not _META_KEY_RE.match(dim):
        raise HTTPException(status_code=422, detail=f"{dim!r} is not a valid tag key")
    if val != TAG_DEFAULT:
        _validate_tag_pair(dim, val)  # same rule as the call path — this value becomes a storage key
    declared = _budget_dims_of(caller.org)
    if dim not in declared:
        # Setting a limit IS the declaration: the tag shows up in usage reports, so a person
        # reasonably expects to be able to cap it without configuring something else first.
        #
        # The BOUND still holds, because it is what keeps the call path cheap — each declared
        # dimension is another indexed lookup on every proxied call and another row per value. Past
        # the limit, refuse and say which ones are in use, since only the team knows which to drop.
        if len(declared) >= _MAX_BUDGET_DIMS:
            raise HTTPException(status_code=422, detail={
                "error": "too_many_budget_dimensions", "dim": dim, "declared": declared,
                "limit": _MAX_BUDGET_DIMS,
                "message": (f"budgets are already set up on {', '.join(declared)} — {_MAX_BUDGET_DIMS} "
                            f"is the limit, because each one is checked on every call. Remove one "
                            f"first if you want to budget on {dim!r} instead."),
            })
        caller.org.budget_dims = [*declared, dim]
        declared = caller.org.budget_dims
    if body.status is not None and body.status not in ("active", "blocked"):
        raise HTTPException(status_code=422, detail="status must be 'active' or 'blocked'")
    row = await _tag_budget(db, org_id, dim, val, create=True)
    row.auto = False  # a human set this: it is policy now, not registry bookkeeping
    sent = body.model_fields_set
    for field in ("daily_cap_micro", "monthly_cap_micro", "calls_per_day", "status", "note"):
        if field in sent:
            setattr(row, field, getattr(body, field))
    row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    return _tag_budget_view(row)


@app.delete("/orgs/{org_id}/budgets/{dim}/{val}")
async def delete_tag_budget(
    org_id: int, dim: str, val: str,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Drop a limit. The tag keeps being recorded and invoiced — only the ceiling goes away."""
    _require_admin_of(org_id, caller)
    row = await _tag_budget(db, org_id, dim, val)
    if row is None:
        raise HTTPException(status_code=404, detail="no budget for that tag")
    await db.delete(row)
    await db.commit()
    return {"deleted": {"dim": dim, "val": val}}


app = APIRouter()
projects_router = app


@app.post("/orgs/{org_id}/projects")
async def create_project(
    org_id: int, body: ProjectIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Create a project — a sub-scope inside the team (admin+). Tools can then be filed under it and
    members scoped to it. Creating one changes nothing on its own: existing tools stay org-wide."""
    _require_admin_of(org_id, caller)
    name = (body.name or "").strip()
    slug = _slugify(name)
    if not name or not slug:
        raise HTTPException(status_code=422, detail="name is required")
    if (await db.execute(select(Project).where(
            Project.org_id == org_id, Project.slug == slug))).scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"a project {slug!r} already exists in this team")
    project = Project(org_id=org_id, name=name, slug=slug, created_by=caller.email)
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return _project_view(project, tool_count=0)


@app.get("/orgs/{org_id}/projects")
async def list_projects(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    """The team's projects. A member scoped to some of them sees only those (the ACL hides what it
    gates, matching how `list_tools` behaves)."""
    if caller.org_id != org_id:
        raise HTTPException(status_code=403, detail="use this team's token")
    projects = (await db.execute(select(Project).where(Project.org_id == org_id))).scalars().all()
    access = caller.membership.project_access
    if caller.role != "owner" and access is not None:
        projects = [p for p in projects if p.id in access]
    counts = dict((await db.execute(
        select(Tool.project_id, func.count(Tool.id)).where(Tool.org_id == org_id).group_by(Tool.project_id)
    )).all())
    return [_project_view(p, tool_count=counts.get(p.id, 0)) for p in projects]


@app.delete("/orgs/{org_id}/projects/{project_id}")
async def delete_project(
    org_id: int, project_id: int,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a project. Its tools are NOT deleted — they fall back to org-wide, which is the safe
    direction (a tool that quietly vanished from every listing would be far worse than one that
    briefly becomes visible to the whole team). Members scoped to it lose that entry.

    The freed tools are what keeps a scoped member from being locked out: they were the member's only
    tools and they are now org-wide, so the member keeps exactly what they had. The scope list itself
    must NOT be widened to do that (see below)."""
    _require_admin_of(org_id, caller)
    project = await db.get(Project, project_id)
    if project is None or project.org_id != org_id:  # 404 across orgs — never confirm another org's ids
        raise HTTPException(status_code=404, detail="unknown project")
    freed = 0
    for tool in (await db.execute(select(Tool).where(Tool.project_id == project_id))).scalars().all():
        tool.project_id = None
        freed += 1
    for m in (await db.execute(select(Membership).where(Membership.org_id == org_id))).scalars().all():
        if m.project_access and project_id in m.project_access:
            # Store the remaining ids AS THEY ARE, empty list included. Collapsing `[]` to NULL here
            # would read as "every project" and hand a member scoped to only this project access to
            # every OTHER project's tools — a privilege escalation triggered by an unrelated delete.
            # `[]` is already the right meaning: org-wide tools only, which now include the freed ones.
            m.project_access = [p for p in m.project_access if p != project_id]
    # A rule scoped to this project can never fire again — and DenyRule.project_id is a foreign key,
    # so a surviving row would dangle (Postgres rejects that; SQLite only hides it). Same sweep-on-
    # departure idiom as teams.drop_member_deny_rules.
    for rule in (await db.execute(select(DenyRule).where(
            DenyRule.project_id == project_id))).scalars().all():
        await db.delete(rule)
    await db.delete(project)
    await db.commit()
    return {"deleted": project_id, "tools_made_org_wide": freed}


app = APIRouter()
policy_router = app


@app.post("/orgs/{org_id}/deny")
async def create_deny_rule(
    org_id: int, body: DenyRuleIn,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    """Block calls to a host / path / method for the whole team, or for one member or agent (admin+).

    Enforced on the proxy AND both run tiers, and it applies to every role including owner — a deny
    rule is a guardrail, not a permission tier."""
    _require_admin_of(org_id, caller)
    host = (body.host or "").strip().lower()
    if "://" in host:  # pasting a base_url is the obvious thing to try, so accept it
        host = urlsplit(host).netloc.lower()
    method = (body.method or "").strip().upper()
    path_prefix = (body.path_prefix or "").strip()
    if method and method not in PROXY_METHODS:
        raise HTTPException(status_code=422, detail=f"method must be one of {list(PROXY_METHODS)}")
    if not (host or path_prefix or method):
        # An all-empty rule matches every request — refuse it rather than silently freezing the org.
        raise HTTPException(status_code=422, detail="give at least one of host, path_prefix or method")
    if body.user_id is not None:
        target = (await db.execute(select(Membership).where(
            Membership.org_id == org_id, Membership.user_id == body.user_id))).scalar_one_or_none()
        if target is None:
            raise HTTPException(status_code=404, detail="not a member of this org")
    if body.project_id is not None:
        project = await db.get(Project, body.project_id)
        if project is None or project.org_id != org_id:  # 404 across orgs, like everywhere else
            raise HTTPException(status_code=404, detail="unknown project")
    rule = DenyRule(org_id=org_id, user_id=body.user_id, project_id=body.project_id,
                    host=host, path_prefix=path_prefix,
                    method=method, note=(body.note or "").strip(), created_by=caller.email)
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return _deny_view(rule)


@app.get("/orgs/{org_id}/deny")
async def list_deny_rules(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    _require_admin_of(org_id, caller)
    rules = (await db.execute(select(DenyRule).where(DenyRule.org_id == org_id))).scalars().all()
    return [_deny_view(r) for r in rules]


@app.get("/orgs/{org_id}/policy/cli-deny")
async def list_cli_deny(
    org_id: int, caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> list[dict]:
    """READ-ONLY: every CLI tool's effective argv deny patterns, so the Policy screen can show the
    whole "what is blocked" picture in one place. These live on the TOOL (treg.json `cli.deny` +
    catalog defaults, see `localrun.effective_profile`), not in the DenyRule table — editing them
    means editing the skill or the catalog, which is why this endpoint only reports (admin+)."""
    _require_admin_of(org_id, caller)
    from . import providers as prov
    out: list[dict] = []
    tools = (await db.execute(select(Tool).where(Tool.org_id == org_id))).scalars().all()
    for tool in tools:
        profile = localrun.effective_profile(tool, (prov.match_skill(tool.name) or {}).get("cli"))
        if not profile or not profile.get("deny"):
            continue
        own = set(profile.get("_own_deny") or [])
        out.append({"tool": tool.name, "enabled": bool(profile.get("enabled")),
                    "patterns": [{"pattern": p,
                                  "source": "skill" if p in own else "catalog"}
                                 for p in profile["deny"]]})
    return out


@app.delete("/orgs/{org_id}/deny/{rule_id}")
async def delete_deny_rule(
    org_id: int, rule_id: int,
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session),
) -> dict:
    _require_admin_of(org_id, caller)
    rule = await db.get(DenyRule, rule_id)
    if rule is None or rule.org_id != org_id:  # 404 across orgs — never confirm another org's ids
        raise HTTPException(status_code=404, detail="unknown rule")
    await db.delete(rule)
    await db.commit()
    return {"deleted": rule_id}
