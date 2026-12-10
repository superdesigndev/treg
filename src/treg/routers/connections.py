"""Credential connection HTTP routes and presentation translation."""

from html import escape
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from .. import oauth_providers
from ..application import connect as connect_use_cases
from ..application import end_users as end_user_use_cases
from ..domain.governance import access as access_policy
from ..domain.identity.access import Caller, _require_can_register, require_member
from .auth import _AUTH_HEAD, _BRAND, _auth_page
from .auth_helpers import trusted_public_base
from .orgs import _require_admin_of
from .resources import _visible_secret_ids
from .responses import connections as res


class OAuthStartIn(BaseModel):
    """Two modes. BYO: supply client_id/client_secret/auth_uri/token_uri/scopes yourself.
    REGISTRY: supply `provider` (+ optional `capability`) and treg fills all of it from its own
    approved app — see oauth_providers.py."""

    name: str = ""  # the secret name to create on success; defaults to the provider service
    provider: str | None = None  # registry service id, e.g. "google-search-console"
    capability: str | None = None  # which scope set to request (default: read)
    # Reconnect/widen an EXISTING connection instead of adding another one. Omit to add.
    connection_id: int | None = None
    client_id: str = ""
    client_secret: str = ""
    auth_uri: str = "https://accounts.google.com/o/oauth2/auth"
    token_uri: str = "https://oauth2.googleapis.com/token"
    scopes: list[str] = []
    redirect_uri: str | None = None  # defaults to treg's public callback


class EndUserConnectIn(BaseModel):
    provider: str  # registry service id, e.g. "instagram"
    capability: str | None = None
    # https URL on one of the team's `connect_return_hosts`; the end user lands there afterwards
    # with `treg_connect=connected|failed` and `provider` in the query. Omit for treg's own page.
    return_url: str = ""
    # Your own readable name for this end user ("Acme Corp"), shown on the dashboard; optional.
    label: str | None = None


class TokenConnectIn(BaseModel):
    provider: str
    token: str


class ResourceRefIn(BaseModel):
    resource_ref: str
    resource_name: str = ""  # the human label, so the UI never has to show "properties/384078430"


class ExtraCredentialIn(BaseModel):
    value: str


class ConnectionRenameIn(BaseModel):
    name: str


_CONNECT_HTTP_ERRORS = {
    "unknown_provider": 404,
    "unknown_connection": 404,
    "invalid_provider": 422,
    "invalid_token_provider": 422,
    "pasted_secret_provider": 422,
    "invalid_token": 422,
    "provider_unreachable": 502,
    "unknown_state": 404,
    "no_resource_discovery": 422,
    "resource_discovery_failed": 502,
    "resource_token_failed": 502,
    "resource_setup_failed": 502,
    "connection_changed": 409,
    "invalid_resource": 422,
    "no_extra_credential": 422,
    "extra_credential_required": 422,
    "all_orgs_forbidden": 403,
    "invalid_name": 422,
    "name_taken": 409,
    "name_in_use": 409,
    "provider_paused": 503,
    "invalid_end_user": 422,
    "invalid_return_url": 422,
    "end_users_disabled": 403,
    "end_user_provider_off": 403,
    "end_user_limit": 409,
    "end_user_rate_limited": 429,
}


def _connect_http_error(exc: connect_use_cases.ConnectError) -> HTTPException:
    return HTTPException(status_code=_CONNECT_HTTP_ERRORS[exc.kind], detail=exc.detail)


oauth_router = APIRouter()


def _request_host(request: Request) -> str:
    return urlsplit(trusted_public_base(request)).hostname or ""


@oauth_router.get("/oauth/providers", response_model=list[res.OAuthProviderListing], response_model_exclude_unset=True)
async def oauth_providers_list() -> list[dict]:
    """Providers treg holds its own approved app for. `configured` is false when this deployment
    hasn't set that provider's client credentials — listed, but its flow can't run here."""
    return oauth_providers.listing()


@oauth_router.post("/oauth/start", response_model=res.OAuthStartOut, response_model_exclude_unset=True)
async def oauth_start(
    body: OAuthStartIn, request: Request, caller: Caller = Depends(require_member),
) -> dict:
    _require_can_register(caller)
    try:
        return await connect_use_cases.start_oauth_connection(
            name=body.name,
            provider_name=body.provider,
            capability=body.capability,
            connection_id=body.connection_id,
            client_id=body.client_id,
            client_secret=body.client_secret,
            auth_uri=body.auth_uri,
            token_uri=body.token_uri,
            scopes=list(body.scopes),
            redirect_uri=body.redirect_uri,
            org_id=caller.org_id,
            owner=caller.email,
            host=_request_host(request),
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


def _require_end_user(caller: Caller, provider: str = "") -> None:
    try:
        access_policy.require_end_user(caller)
        if provider:
            access_policy._require_tool_access(caller, provider)
    except access_policy.AccessPolicyError as exc:
        raise HTTPException(status_code=403, detail=exc.detail) from exc


@oauth_router.post("/end-users/{external_id}/connect", response_model=res.OAuthStartOut, response_model_exclude_unset=True)
async def end_user_connect(
    external_id: str, body: EndUserConnectIn, request: Request, caller: Caller = Depends(require_member),
) -> dict:
    """A consent link for one of the team's end users to connect their own account through treg's
    app. Give `consent_url` to that end user; it works once, for a limited time."""
    _require_can_register(caller)
    _require_end_user(caller, body.provider)
    try:
        return await connect_use_cases.start_oauth_connection(
            name="", provider_name=body.provider, capability=body.capability,
            connection_id=None, client_id="", client_secret="", auth_uri="", token_uri="",
            scopes=[], redirect_uri=None, org_id=caller.org_id, owner=caller.email,
            end_user_external_id=external_id, return_url=body.return_url, end_user_label=body.label,
            host=_request_host(request),
        )
    except connect_use_cases.ConnectError as exc:
        raise HTTPException(status_code=_CONNECT_HTTP_ERRORS[exc.kind], detail={
            "error": exc.kind, "message": exc.detail}) from exc


_END_USER_HTTP_ERRORS = {"invalid_end_user": 422, "unknown_end_user": 404, "unknown_connection": 404}


def _end_user_http_error(exc: end_user_use_cases.EndUserError) -> HTTPException:
    return HTTPException(status_code=_END_USER_HTTP_ERRORS[exc.kind], detail=exc.detail,
                         headers={"X-Treg-Error-Code": exc.kind})


@oauth_router.get("/end-users", response_model=res.EndUserPage)
async def end_users_list(
    after: int = 0, limit: int = 50, q: str = "", provider: str = "", attention: bool = False,
    caller: Caller = Depends(require_member),
) -> dict:
    """The team's end users, oldest first, with `total` matching the filters. `q` searches the id
    (from its start) and the label; `provider` keeps those connected to it; `attention=true` keeps
    those with a connection that is broken or about to stop working. Pass `next` back as `after`."""
    _require_end_user(caller)
    return await end_user_use_cases.list_end_users(
        org_id=caller.org_id, after=after, limit=limit, q=q, provider=provider, attention=attention)


@oauth_router.get("/end-users/{external_id}", response_model=res.EndUserDetail)
async def end_user_detail(external_id: str, caller: Caller = Depends(require_member)) -> dict:
    """One end user's connections, with status and expiry. No token material."""
    _require_end_user(caller)
    try:
        return await end_user_use_cases.get_end_user(org_id=caller.org_id, external_id=external_id)
    except end_user_use_cases.EndUserError as exc:
        raise _end_user_http_error(exc) from exc


class EndUserLimitsIn(BaseModel):
    # Per UTC day. null = the team's limit for every end user, -1 = no limit. Leave one out to keep it.
    daily_cap_micro: int | None = Field(default=None, ge=-1)
    calls_per_day: int | None = Field(default=None, ge=-1, le=2**31 - 1)


@oauth_router.put("/end-users/{external_id}/limits", response_model=res.EndUserLimitsOut)
async def end_user_limits(
    external_id: str, body: EndUserLimitsIn, caller: Caller = Depends(require_member),
) -> dict:
    """Set what one end user may spend from the team's balance, and how many calls they may make, per day. Admin+."""
    _require_admin_of(caller.org_id, caller)
    try:
        return await end_user_use_cases.set_end_user_limits(
            org_id=caller.org_id, external_id=external_id, limits=body.model_dump(exclude_unset=True))
    except end_user_use_cases.EndUserError as exc:
        raise _end_user_http_error(exc) from exc


@oauth_router.delete("/end-users/{external_id}/connections/{provider}", response_model=res.EndUserConnectionRemoved)
async def end_user_connection_remove(
    external_id: str, provider: str, caller: Caller = Depends(require_member),
) -> dict:
    _require_can_register(caller)
    _require_end_user(caller, provider)
    try:
        return await end_user_use_cases.remove_end_user_connection(
            org_id=caller.org_id, external_id=external_id, provider=provider)
    except end_user_use_cases.EndUserError as exc:
        raise _end_user_http_error(exc) from exc


@oauth_router.delete("/end-users/{external_id}", response_model=res.EndUserRemoved)
async def end_user_remove(external_id: str, caller: Caller = Depends(require_member)) -> dict:
    """Forget the end user and every connection they made."""
    _require_can_register(caller)
    _require_end_user(caller)
    try:
        held = await end_user_use_cases.get_end_user(org_id=caller.org_id, external_id=external_id)
        for connection in held["connections"]:
            _require_end_user(caller, connection["provider"])
        return await end_user_use_cases.remove_end_user(org_id=caller.org_id, external_id=external_id)
    except end_user_use_cases.EndUserError as exc:
        raise _end_user_http_error(exc) from exc


_PICK_STYLE = (
    "<style>.card{text-align:left}.picks{display:grid;gap:8px;margin:18px 0 20px}"
    ".pick{display:flex;gap:10px;align-items:center;padding:10px 12px;border:1px solid var(--line2);"
    "border-radius:12px;cursor:pointer}.pick:hover{background:var(--hover)}"
    ".pick small{display:block;color:var(--muted2);font-family:var(--mono);font-size:11.5px}"
    ".pbtn{width:100%}</style>"
)


def _pick_page(listing: dict, token: str, error: str = "") -> HTMLResponse:
    label, plural = escape(listing["resource_label"]), escape(listing["resource_plural"])
    rows = "".join(
        f'<label class="pick"><input type="radio" name="resource" value="{escape(str(r["id"]))}"'
        f'{" checked" if i == 0 else ""} required><span>{escape(str(r.get("label") or r["id"]))}'
        f'<small>{escape(str(r["id"]))}</small></span></label>'
        for i, r in enumerate(listing["resources"]) if r.get("id")
    )
    if not rows:
        return _auth_page("Nothing to choose", escape(
            listing.get("setup_detail") or f"This account has no {plural}. Fix that, then connect again."),
            ok=False, status=409)
    note = f'<p style="color:var(--red)">{escape(error)}</p>' if error else ""
    html = (
        f"{_AUTH_HEAD}{_PICK_STYLE}<body><div class=\"wrap\"><div class=\"card\">{_BRAND}"
        f"<h1>Choose your {label}</h1><p>{escape(listing["team"])} uses treg to connect your account. Choose the {label} it may act on.</p>{note}"
        f'<form method="post" action="/oauth/pick"><input type="hidden" name="t" value="{escape(token)}">'
        f'<div class="picks">{rows}</div><button class="pbtn" type="submit">Continue</button></form>'
        "</div></div></body></html>"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@oauth_router.get("/oauth/pick", response_model=None, response_class=HTMLResponse)
async def oauth_pick_page(request: Request, t: str = ""):
    """After an end user's consent: choose the account (a Facebook Page) the connection acts on.
    The single-use token in the address, handed to this browser by the callback, is the only key."""
    try:
        listing = await connect_use_cases.end_user_pick_choices(
            token=t, client_factory=lambda: request.app.state.http)
    except connect_use_cases.ConnectError as exc:
        if exc.kind == "unknown_state":
            return _auth_page("Link expired", "Start the connect again from the app.", ok=False, status=404)
        return _auth_page("Connect paused", "Could not list your accounts just now. Reload to try again.",
                          ok=False, status=502)
    return _pick_page(listing, t)


@oauth_router.post("/oauth/pick", response_model=None, response_class=HTMLResponse)
async def oauth_pick(request: Request, t: str = Form(""), resource: str = Form("")):
    try:
        outcome = await connect_use_cases.end_user_pick(
            token=t, resource_ref=resource, client_factory=lambda: request.app.state.http)
    except connect_use_cases.ConnectError as exc:
        if exc.kind == "unknown_state":
            return _auth_page("Link expired", "Start the connect again from the app.", ok=False, status=404)
        if exc.kind == "invalid_resource":
            listing = await connect_use_cases.end_user_pick_choices(
                token=t, client_factory=lambda: request.app.state.http)
            return _pick_page(listing, t, str(exc.detail))
        return _auth_page("Connect failed", "Could not use that account. Reload to try again.",
                          ok=False, status=502)
    if outcome.return_redirect:
        return RedirectResponse(outcome.return_redirect, status_code=303)
    return await _end_user_connected(outcome)


async def _end_user_connected(outcome: connect_use_cases.OAuthCallbackOutcome) -> HTMLResponse:
    team = escape(await connect_use_cases.team_name(outcome.org_id))
    return _auth_page(
        "Connected", f"{team} uses treg to connect your account. It is connected, so you can close this tab.")


@oauth_router.get("/oauth/callback", response_model=None, response_class=HTMLResponse)
async def oauth_callback(
    request: Request, state: str = "", code: str = "", error: str = "",
):
    outcome = await connect_use_cases.complete_oauth_connection(
        state=state, code=code, error=error, client_factory=lambda: request.app.state.http,
    )
    if outcome.pick_token:
        return RedirectResponse(f"/oauth/pick?t={quote(outcome.pick_token)}", status_code=303)
    if outcome.return_redirect:
        return RedirectResponse(outcome.return_redirect, status_code=303)
    if outcome.kind == "invalid":
        return _auth_page("Connect failed", "Invalid or expired authorization link.", ok=False, status=404)
    if outcome.for_end_user and outcome.kind in {"connected", "done"}:
        return await _end_user_connected(outcome)
    if outcome.kind == "done":
        return _auth_page("Connected", "You can close this tab.")
    if outcome.kind == "choice_unfinished":
        return _auth_page("Not connected yet", "You have not chosen an account. Start the connect again.", ok=False, status=400)
    if outcome.kind == "already_failed":
        return _auth_page("Connect failed", "This link is no longer valid. Start the connect again.", ok=False, status=400)
    if outcome.kind == "expired":
        return _auth_page("Connect failed", "This authorization link expired. Start the connect again.", ok=False, status=400)
    if outcome.kind == "authorization_failed":
        return _auth_page("Connect failed", "Authorization failed. You can close this tab and try again.", ok=False, status=400)
    if outcome.kind == "turned_off":
        return _auth_page("Not available", "This connection is turned off. Ask the app that sent you here.", ok=False, status=400)
    if outcome.kind == "exchange_retry":
        return _auth_page("Connect paused", "Could not reach the provider just now. Reload this page to try again.", ok=False, status=502)
    if outcome.kind == "exchange_failed":
        return _auth_page("Connect failed", "Token exchange failed. You can close this tab and try again.", ok=False, status=502)
    return _auth_page("Connected", "You can close this tab and return to the terminal.")


token_router = APIRouter()


@token_router.post("/connections/token", response_model=res.Connection)
async def connect_with_token(
    body: TokenConnectIn, request: Request,
    caller: Caller = Depends(require_member),
) -> dict:
    """Connect a provider the user brings a pasted credential for — a bot token (Slack) or an API
    key (Apollo, TikHub, Semrush, …).

    The credential is VERIFIED against the provider's probe before anything is stored. Saving an
    unverified credential just moves the failure to the first real call, by which point the user
    has left the setup screen and has no idea which of the steps they got wrong."""
    _require_can_register(caller)
    try:
        return await connect_use_cases.connect_with_pasted_secret(
            provider_name=body.provider,
            raw_token=body.token,
            org_id=caller.org_id,
            owner=caller.email,
            client_factory=lambda: request.app.state.http,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


status_router = APIRouter()


@status_router.get("/oauth/status/{state}", response_model=res.OAuthStatus)
async def oauth_status(
    state: str, caller: Caller = Depends(require_member),
) -> dict:
    try:
        return await connect_use_cases.get_oauth_status(state=state, org_id=caller.org_id)
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


resources_router = APIRouter()


@resources_router.get("/connections", response_model=list[res.ConnectionListItem], response_model_exclude_unset=True)
async def list_connections(
    caller: Caller = Depends(require_member),
) -> list[dict]:
    """Every OAuth credential in the org, with health AND expiry. Metadata only — no token material."""
    return await connect_use_cases.list_connections(org_id=caller.org_id)


@resources_router.get("/connections/{secret_id}/resources", response_model=res.ConnectionResources)
async def connection_resources(
    secret_id: int, request: Request,
    caller: Caller = Depends(require_member),
) -> dict:
    """What this connection can act on — GSC sites, and later GA properties / Ads accounts.

    Live-fetched rather than stored: the answer changes when the user gains or loses access
    upstream, and a stale picker is worse than no picker."""
    try:
        return await connect_use_cases.list_connection_resources(
            secret_id=secret_id,
            org_id=caller.org_id,
            client_factory=lambda: request.app.state.http,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


@resources_router.post("/connections/{secret_id}/resource", response_model=res.Connection)
async def set_connection_resource(
    secret_id: int, body: ResourceRefIn, request: Request,
    caller: Caller = Depends(require_member),
) -> dict:
    try:
        return await connect_use_cases.select_connection_resource(
            secret_id=secret_id,
            resource_ref=body.resource_ref,
            resource_name=body.resource_name,
            org_id=caller.org_id,
            client_factory=lambda: request.app.state.http,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


management_router = APIRouter()


@management_router.post("/connections/{secret_id}/extra-credential", response_model=res.ConnectionWithTool)
async def set_extra_credential(
    secret_id: int, body: ExtraCredentialIn,
    caller: Caller = Depends(require_member),
) -> dict:
    """Supply the second credential a provider needs, and finish building its tool.

    Google Ads takes the user's OAuth bearer AND a developer-token header from an approved manager
    account. treg can't invent the latter, so the connect deliberately stops short of a tool. This
    is the other half: store the extra credential and provision the tool with BOTH bindings, so the
    connection goes from "connected but uncallable" to actually usable."""
    _require_can_register(caller)
    try:
        return await connect_use_cases.supply_extra_credential(
            secret_id=secret_id,
            value=body.value,
            org_id=caller.org_id,
            owner=caller.email,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


@management_router.patch("/connections/{secret_id}", response_model=res.Connection)
async def rename_connection(
    secret_id: int, body: ConnectionRenameIn,
    caller: Caller = Depends(require_member),
) -> dict:
    """Rename a connected account. The name is the tool name an agent calls, so with several
    accounts on one provider this is how `instagram-2` becomes `instagram-acme`."""
    _require_can_register(caller)
    try:
        return await connect_use_cases.rename_connection(
            secret_id=secret_id, name=body.name, org_id=caller.org_id,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


@management_router.delete("/connections/{secret_id}", response_model=res.ConnectionRevoked)
async def revoke_connection(
    secret_id: int, caller: Caller = Depends(require_member),
) -> dict:
    """Disconnect, and take the provider's own tool with it.

    A tool left bound to a deleted credential isn't "still configured" — it's broken, and it says so
    only at call time with "a bound secret is missing". We remove the tool treg auto-provisioned for
    this provider (that's treg's creation, not the user's) and drop the dead binding from any tool
    the user built themselves, leaving their other bindings intact."""
    _require_can_register(caller)
    try:
        return await connect_use_cases.revoke_connection(
            secret_id=secret_id, org_id=caller.org_id,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


health_router = APIRouter()


@health_router.post("/health/run", response_model=res.HealthRun)
async def run_health(
    request: Request, all_orgs: bool = False,
    caller: Caller = Depends(require_member),
) -> dict:
    try:
        return await connect_use_cases.run_connection_health(
            all_orgs=all_orgs,
            is_superadmin=caller.user.is_superadmin,
            org_id=caller.org_id,
            client_factory=lambda: request.app.state.http,
        )
    except connect_use_cases.ConnectError as exc:
        raise _connect_http_error(exc) from exc


@health_router.get("/health", response_model=list[res.CredentialHealthListItem])
async def get_health(
    caller: Caller = Depends(require_member),
) -> list[dict]:
    return await connect_use_cases.list_connection_health(
        org_id=caller.org_id,
        visible_ids_for=lambda db: _visible_secret_ids(caller, db),
    )
