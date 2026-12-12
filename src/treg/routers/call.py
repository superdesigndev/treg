"""HTTP adapters for the proxied call surface."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from .. import analytics
from .. import audit
from .. import hints
from ..application import agent_payments, daily_free
from ..application.call import call_errors, controls
from ..application.call import reserve as call_reserve
from ..application.call import sponsored as sponsored_call
from ..application.call.access import catalog_endpoint_access as get_catalog_endpoint_access
from ..application.call.controls import Control, Entry
from ..application.call.access import MAX_ACCESS_ENDPOINTS
from ..application.call.access import catalog_endpoints_access as get_catalog_endpoints_access
from ..application.call.idempotency import (
    _release_idempotent_claim as release_idempotent_claim,
)
from ..application.call.resolve import (
    QueryValues,
    _may_have_body as may_have_body,
)
from ..application.call.service import (
    _refusal_kind,
    _tool_called_props,
    create_call_context,
    execute_call,
)
from ..application.call.invite import catalog_endpoint, invitation, review_endpoint
from ..application.call.intake import (
    META_HEADER,
    CallMeta,
    _parse_call_meta as parse_call_meta,
)
from ..application.call.types import (
    SUPPRESSION_REFUSALS,
    CallerSnapshot,
    CallFailure,
    CallInput,
    Origin,
    SponsoredCall,
    UpstreamResponse,
)
from ..caller_metadata import _client_of
from ..call_surface import split_call_path
from ..client_identity import mcp_host
from ..config import get_settings
from ..ids import new_id
from ..domain.catalog import store as catalog_store
from ..domain.governance import access as access_policy
from ..domain.governance import usage as usage_policy
from ..domain.identity import api_keys as managed_keys
from ..domain.identity.access import Caller, require_member
from ..infra.db import answers_db_busy, get_session
from ..infra import org_concurrency, org_flow_control, org_traffic
from ..models import Tool
from . import call_request
from .auth import _client_ip


app = APIRouter()
router = app


_CLIENT_GONE = "the client closed the request before sending its body"


class _HttpRequestBody:
    def __init__(self, request: Request) -> None:
        self._request = request

    def stream(self):
        return self._request.stream()

    async def read(self) -> bytes:
        try:
            return await self._request.body()
        except ClientDisconnect as exc:
            raise CallFailure("client_disconnected", status_code=499, detail=_CLIENT_GONE) from exc

    async def read_at_most(self, limit: int) -> bytes | None:
        """The whole body when it is at most `limit` bytes; None, with the rest left unread, when
        it is longer."""
        request = self._request
        if hasattr(request, "_body"):
            return request._body if len(request._body) <= limit else None
        chunks: list[bytes] = []
        size = 0
        try:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    return None
                chunks.append(chunk)
        except ClientDisconnect as exc:
            raise CallFailure("client_disconnected", status_code=499, detail=_CLIENT_GONE) from exc
        # Starlette's own body cache: the relay reads the same bytes again through `body()`.
        request._body = b"".join(chunks)
        return request._body


class _LeasedStreamingResponse(StreamingResponse):
    """Retain the root slot through send/disconnect errors as well as body iteration."""

    def __init__(self, response: StreamingResponse, slot, close) -> None:
        super().__init__(response.body_iterator, status_code=response.status_code,
                         background=response.background)
        self.raw_headers = response.raw_headers
        self._slot = slot
        self._close = close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._slot.finish(self._close)


def _http_upstream_response(upstream: UpstreamResponse) -> StreamingResponse:
    async def body_stream():
        completed = False
        try:
            async for chunk in upstream.body_stream:
                yield chunk
            completed = True
        finally:
            # A normal stream closes from Starlette's background task after the final ASGI body
            # frame. Error, disconnect, and cancellation never reach that frame, so close here.
            if not completed:
                await upstream.close()

    response = StreamingResponse(
        body_stream(),
        status_code=upstream.status,
        background=BackgroundTask(upstream.close),
    )
    response.raw_headers = list(upstream.raw_headers)
    return response


def _attach_async_descriptor(upstream: UpstreamResponse, context, rest: str = "") -> None:
    """Attach static catalog metadata before Starlette starts the upstream body stream.

    An idempotent replay returns before marketplace resolution, so the endpoint is taken from the
    path itself: a `--await` retry of a stored submission must still learn how to poll the task
    that is already running, or it would print the body and stop."""
    marketplace = context.marketplace
    endpoint_id = marketplace.endpoint_id if marketplace is not None else rest.split("?", 1)[0]
    endpoint = catalog_store.load().by_id.get(endpoint_id)
    descriptor = endpoint.get("async") if endpoint else None
    if not descriptor:
        return
    value = json.dumps(descriptor, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    upstream.raw_headers = tuple(
        (name, existing) for name, existing in upstream.raw_headers
        if name.lower() != b"x-treg-async"
    ) + ((b"x-treg-async", value),)


def _require_tool_use_http(caller: Caller, tool: Tool) -> None:
    try:
        access_policy._require_tool_use(caller, tool)
    except access_policy.AccessPolicyError as exc:
        raise HTTPException(status_code=403, detail=exc.detail) from exc


async def _enforce_daily_cap(caller: Caller, db: AsyncSession) -> None:
    """The run surfaces' door to the per-user daily cap - the SAME gate `/call/` goes through
    (`application/call/authorize.py`), so a member cannot dodge the cap by switching path. Commits,
    because the gate takes the slot with a write and this request's session is the only owner."""
    try:
        await usage_policy.enforce_daily_cap(caller, db)
    except usage_policy.UsagePolicyError as exc:
        await db.commit()
        raise HTTPException(status_code=429, detail=exc.detail) from exc
    await db.commit()


_log = logging.getLogger("treg")

def _translate_call_failure(exc: CallFailure, *, routed: str | None = None) -> HTTPException:
    headers = {"X-Treg-Error-Code": exc.kind}
    if exc.retry_after_s is not None:
        headers["Retry-After"] = str(exc.retry_after_s)
    if routed:
        headers["X-Treg-Routed-Tool"] = routed
    return HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers)


def _parse_call_meta(request: Request, caller: Caller | None = None) -> CallMeta:
    try:
        return parse_call_meta(request.headers.get(META_HEADER), caller)
    except CallFailure as exc:
        raise _translate_call_failure(exc) from exc


async def _release_idempotent_claim(request: Request) -> None:
    claim = getattr(request.state, "idem_claim", None)
    request.state.idem_claim = None
    await release_idempotent_claim(claim)


def _query_values(request: Request) -> QueryValues:
    return QueryValues(tuple(request.query_params.multi_items()))


def _may_have_body(request: Request) -> bool:
    return may_have_body(tuple(request.headers.raw))


def _call_rest(request: Request, context: object | None) -> str:
    rest = getattr(getattr(context, "input", None), "raw_rest", None)
    if rest is not None:
        return rest
    call_path = split_call_path(request.url.path)
    return call_path[1] if call_path else request.url.path.lstrip("/")


def _capture_exceptional_call(
    request: Request, *, call_ref: str, status_code: int, failure_kind: str,
) -> None:
    """Mirror a call that never reached the normal audit funnel without leaking request data."""
    context = getattr(request.state, "call_context", None)
    marketplace = getattr(context, "marketplace", None)
    target = getattr(context, "target", None)
    rest = _call_rest(request, context)
    tool_name = (
        getattr(marketplace, "endpoint_id", None)
        or getattr(getattr(target, "tool", None), "name", None)
        or rest.split("/", 1)[0]
        or "-"
    )
    props = _tool_called_props(
        request.method, call_request.split(request.headers.raw)[1],
        tool_name=tool_name,
        status_code=status_code,
        call_ref=call_ref,
        own_tool=(False if marketplace is not None else True if target is not None else None),
        refused_by=None,
        answered=False,
    ) | {"failure_kind": failure_kind, "provider": None, "endpoint_id": None}
    if marketplace is not None:
        props |= {
            "provider": marketplace.provider,
            "endpoint_id": marketplace.endpoint_id,
            "tier": marketplace.tier,
            "metered": marketplace.metered,
            "cost_type": marketplace.cost_type,
        }
    elif target is not None:
        props["provider"] = urlsplit(target.upstream).hostname or ""
    org_id, email = getattr(request.state, "call_identity", (None, ""))
    team_slug = getattr(request.state, "call_team_slug", "")
    request.state.call_failure_kind = props["failure_kind"]
    analytics.capture(
        email or "anonymous",
        "tool_called",
        props,
        groups={"team": team_slug} if org_id is not None and team_slug else None,
    )


async def _stamp_call_exit(
    request: Request,
    resp: Response,
    status_code: int,
    *,
    failure_kind: str | None = None,
    refused_by: str | None = None,
) -> None:
    """Give one call-surface exit the three things every other exit gets: the id that joins the response
    to the audit row, the row itself, and the release of any idempotency label the request took.

    Shared by the two handlers that answer a call without reaching `call_tool`'s own bookkeeping.
    Identity comes from `request.state` (stashed at handler entry); an exit that failed before the
    caller was resolved records an anonymous row, which is still the fact that someone knocked."""
    call_ref = getattr(request.state, "call_ref", "") or new_id()
    request.state.call_ref = call_ref
    resp.headers["X-Treg-Call-Id"] = call_ref
    if (cost_micro := getattr(request.state, "call_cost_micro", None)) is not None:
        resp.headers["X-Treg-Cost-Micro"] = str(cost_micro)
    if not getattr(request.state, "call_audited", False):
        org_id, email = getattr(request.state, "call_identity", (None, ""))
        key_id, key_name, key_prefix = getattr(request.state, "call_key", (None, None, None))
        if status_code == 401 and key_prefix is None:
            key_prefix = managed_keys.refused_credential_label(
                request.headers.get("x-treg-token", ""))
        context = getattr(request.state, "call_context", None)
        rest = _call_rest(request, context)
        failure = getattr(request.state, "call_failure", None)
        if refused_by is None and getattr(failure, "kind", None) in call_reserve.LIMIT_CHECK_UNAVAILABLE:
            refused_by = "capacity"
        refused_by = refused_by or _refusal_kind(status_code)
        path = request.url.path
        if getattr(failure, "kind", None) in SUPPRESSION_REFUSALS:
            path = "/call/" + rest.split("/", 1)[0]
        if not getattr(request.state, "call_unrecorded", False):
            audit.record_call(
                org_id=org_id, user_email=email, tool_name=rest.split("/", 1)[0] or "—",
                method=request.method, path=path, status_code=status_code,
                client=_client_of(request), refused_by=refused_by,
                api_key_id=key_id, api_key_name=key_name, api_key_prefix=key_prefix,
                telemetry={"call_ref": call_ref, "tags": getattr(request.state, "call_pins", None),
                           "end_user_id": getattr(getattr(context, "meta", None), "end_user_id", None)})
        marketplace = getattr(context, "marketplace", None)
        call_errors.emit(
            status_code, org_id=org_id, call_ref=call_ref,
            road=("catalog" if marketplace is not None
                  else "own_tool" if getattr(context, "target", None) is not None else "unresolved"),
            endpoint_id=getattr(marketplace, "endpoint_id", None),
            provider=getattr(marketplace, "provider", None),
            tier=getattr(marketplace, "tier", None), refused_by=refused_by,
            failure=failure, kind=failure_kind,
            billed_oauth=bool(getattr(marketplace, "billed_oauth", False)), answered=False)
        if failure_kind:
            _capture_exceptional_call(
                request, call_ref=call_ref, status_code=status_code, failure_kind=failure_kind)
        request.state.call_audited = True
    await _release_idempotent_claim(request)


@app.get("/catalog/endpoints/{endpoint_id}/access", include_in_schema=False)
async def catalog_endpoint_access(
    endpoint_id: str, authorization_method: str = "",
    caller: Caller = Depends(require_member), db: AsyncSession = Depends(get_session)
) -> dict:
    """Translate the catalog access use case into HTTP."""
    try:
        return await get_catalog_endpoint_access(
            endpoint_id=endpoint_id,
            authorization_method=authorization_method,
            caller=caller,
            db=db,
        )
    except CallFailure as exc:
        raise _translate_call_failure(exc) from exc


class CatalogAccessBatch(BaseModel):
    endpoint_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=256)]] = Field(
        max_length=MAX_ACCESS_ENDPOINTS,
    )
    daily_free: bool = True


@app.post("/catalog/endpoints/access", include_in_schema=False)
async def catalog_endpoints_access(
    body: CatalogAccessBatch, request: Request, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Which credential would serve each endpoint, and `daily_free` (`daily_free.offers`) for the
    sponsored ones the team may call with `:free` and `daily_free_routed` for the routed ones with
    such a provider under them, asked once the access reads are done; or `daily_free_unsupported`,
    why this request is offered none. With `daily_free` false, the access alone: the asker already
    holds the offers."""
    from .sponsored import remembered_caller   # sponsored imports this module
    results = await get_catalog_endpoints_access(endpoint_ids=body.endpoint_ids, caller=caller, db=db)
    if not body.daily_free:
        return {"results": results}
    if why := daily_free.unsupported(request.headers, CallerSnapshot.capture(caller)):
        return {"results": results, "daily_free_unsupported": why}

    async def who():
        await db.close()
        return await remembered_caller(request)
    offered = await daily_free.offers(body.endpoint_ids, who, request.headers)
    return {"results": results, **({"daily_free": offered.rows} if offered.rows else {}),
            **({"daily_free_routed": list(offered.routed)} if offered.routed else {})}


_INVITATION_HEADERS = ("X-Treg-Hint", "X-Treg-Hint-Text", "X-Treg-Review")
_ROUTED_FALLBACK_FAILURE_KINDS = frozenset({
    "share_busy", "provider_rate_limited", "provider_capacity", "provider_paused", "upstream_busy",
    "connect_failed", "read_timeout", "platform_account_retired", "platform_account_split",
    "platform_account_unavailable",
})


def _capture_hint(request: Request, context, kind: str, variant: int | None = None) -> None:
    """One event per invitation actually sent, on every surface: the response-rate denominator.
    Attachment is not display; the surface's `X-Treg-Client` says who was asked."""
    slug = context.input.caller.org.slug
    client = _client_of(request)
    analytics.capture(analytics.SERVER_DISTINCT_ID, "hint_attached", {
        "kind": kind, "call_id": context.call_ref, "client": client,
        **mcp_host(request.headers, client),
        "endpoint_id": catalog_endpoint(context),
        **({"variant": variant} if variant is not None else {}),
        **({"budget": context.review_budget, "credited_endpoint": review_endpoint(context)}
           if kind == "review" else {}),
    }, groups={"team": slug} if slug else None)


async def member_or_payer(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> Caller | None:
    """`require_member`, except that a `/call/` request carrying no treg credential at all (no
    token header, even an empty one, and no session cookie) returns None for the agent-payments
    path while that feature is on. Any credential, valid or not, takes the account path."""
    if (agent_payments.enabled() and "x-treg-token" not in request.headers
            and "treg_session" not in request.cookies):
        return None
    return await require_member(request, x_treg_token, x_treg_org, treg_session, db)


@app.api_route(
    "/call/{rest:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def call_tool(
    rest: str,
    request: Request,
    caller: Caller | None = Depends(member_or_payer),
):
    if caller is None:
        return await _paid_call(rest, request)
    prefix = "/catalog/call/" if getattr(request.state, "catalog_only", False) else "/call/"
    return await run_call_surface(rest, request, caller, prefix=prefix, finish=_relay_answer)


async def _paid_call(rest: str, request: Request) -> Response:
    """A keyless call that pays for itself (docs/context/architecture/agent-payments.md). A call
    the payment path does not serve answers exactly as an unauthenticated call always has."""
    if reason := agent_payments.unserved(rest, request.method):
        raise HTTPException(status_code=401, detail=agent_payments.NotServed(reason).detail)
    try:
        await agent_payments.limit_request(request.headers, _client_ip(request))
    except agent_payments.RateLimited as exc:
        return await _payment_refusal(request, 429, exc.detail, [("Retry-After", "60")])
    body = await _capped_body(request) if _may_have_body(request) else b""
    raw_path = request.scope.get("raw_path")
    try:
        paid = await agent_payments.open_call(
            rest=rest, method=request.method,
            path=raw_path.decode("ascii", "replace") if raw_path else request.url.path,
            query=request.url.query or "", query_items=tuple(request.query_params.multi_items()),
            body=body, headers=request.headers, raw_headers=request.headers.raw)
    except agent_payments.NotServed as exc:
        raise HTTPException(status_code=401, detail=exc.detail) from None
    except agent_payments.RateLimited as exc:
        return await _payment_refusal(request, 429, exc.detail, [("Retry-After", "60")])
    except agent_payments.PaymentChallenge as exc:
        return await _payment_refusal(request, 402, exc.detail, exc.headers)
    except agent_payments.PaymentPending as exc:
        return await _payment_refusal(request, 503, exc.detail, [])
    except agent_payments.PayerSuspended as exc:
        return await _payment_refusal(request, 403, exc.detail, [])
    # The wallet's credit is its team's balance, which decided whether this payment draws it:
    # no reservation of the call moves that balance into the allowance (`keyless_payer`).
    keyless = call_reserve.keyless_payer.set(True)
    try:
        response = await run_call_surface(rest, request, paid.caller, prefix="/call/",
                                          finish=_relay_answer, headers=paid.headers)
    except HTTPException as exc:
        if exc.status_code == 402 and paid.admission.settlement is None:
            # The credit was spent by another call between the check and the hold: ask this
            # wallet to pay, as a payment client expects of a 402.
            challenge = await agent_payments.credit_short(paid.paid, int(paid.caller.org.id))
            return await _payment_refusal(request, 402, challenge.detail, challenge.headers)
        if exc.status_code == 402:
            # A payment client answers every 402 with a payment; treg's own balance refusal is
            # not a payment challenge.
            exc.status_code = 503
        exc.headers = {"Cache-Control": "private", **(exc.headers or {}),
                       **dict(await paid.answer_headers())}
        raise
    finally:
        call_reserve.keyless_payer.reset(keyless)
    for name, value in await paid.answer_headers():
        response.headers[name] = value
    for name, value in paid.receipt_headers(response.status_code):
        response.headers.append(name, value)
    response.headers.setdefault("Cache-Control", "private")
    return response


@app.get(agent_payments.CREDIT_PATH, include_in_schema=False)
async def agent_payment_credit(request: Request) -> Response:
    """A keyless wallet's credit on one network, after a zero-amount proof
    (docs/context/architecture/agent-payments.md). Not found while the feature is off."""
    if not agent_payments.enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        await agent_payments.limit_request(request.headers, _client_ip(request))
        view = await agent_payments.credit_of(request.headers)
    except agent_payments.NotEnabled:
        raise HTTPException(status_code=404, detail="Not Found") from None
    except agent_payments.RateLimited as exc:
        return _credit_refusal(429, exc.detail, [("Retry-After", "60")])
    except agent_payments.PaymentChallenge as exc:
        return _credit_refusal(402, exc.detail, exc.headers)
    return JSONResponse(view, headers={"Cache-Control": "no-store"})


def _credit_refusal(status: int, detail: dict, headers: list[tuple[str, str]]) -> Response:
    resp = JSONResponse({"detail": detail}, status_code=status)
    for name, value in headers:
        resp.headers.append(name, value)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Treg-Error"] = "1"
    return resp


async def _capped_body(request: Request) -> bytes:
    limit = agent_payments.MAX_BODY_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    chunks, size = [], 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail="request body too large")
            chunks.append(chunk)
    except ClientDisconnect as exc:
        failure = CallFailure("client_disconnected", status_code=499, detail=_CLIENT_GONE)
        request.state.call_failure = failure
        raise _translate_call_failure(failure) from exc
    body = b"".join(chunks)
    # Starlette serves a later `request.body()` / `request.stream()` from `_body` once the stream
    # has been consumed; the call road reads the body again through those.
    request._body = body
    return body


async def _payment_refusal(request: Request, status: int, detail: dict,
                           headers: list[tuple[str, str]]) -> Response:
    resp = JSONResponse({"detail": detail}, status_code=status)
    for name, value in headers:
        resp.headers.append(name, value)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Treg-Error"] = "1"
    # A 402 here asks a keyless caller to pay or prove a wallet: a step of the payment, not a
    # balance refusal.
    await _stamp_call_exit(request, resp, status, refused_by="payment" if status == 402 else None)
    return resp


async def _relay_answer(request: Request, context, upstream: UpstreamResponse, rest: str) -> Response:
    """`/call/`'s ending: the provider's answer, streamed unchanged, with the optional invitation."""
    _attach_async_descriptor(upstream, context, rest)
    response = _http_upstream_response(upstream)
    # Invitations and routed guidance belong to treg, even on a team's own tools.
    for name in (*_INVITATION_HEADERS, "X-Treg-Routed-Tool"):
        del response.headers[name]
    try:
        # Optional invitation, decided before the body streams (application/call/invite.py).
        declared_hints = hints.hints_header(request.headers)
        kind = None
        served_via = response.headers.get("X-Treg-Served-Via") or ""
        if (not response.headers.get("X-Treg-Upstream-Failed")
                and not context.result_error
                and not served_via.startswith("overflow:")):
            kind = await invitation(
                context, response.status_code,
                replayed=bool(response.headers.get("X-Treg-Idempotent-Replay")),
                accepts=hints.accepted_kinds(declared_hints, _client_of(request)),
            )
        if kind is not None:
            response.headers["X-Treg-Hint"] = kind
            if kind == "review":
                response.headers["X-Treg-Review"] = "requested"  # read by CLI <= 0.18
            variant = None
            # Words only for a client that declared what it shows: an older one prints its own
            # line, and these name flags (`--rows`) its release may not have.
            if kind == "mark" or declared_hints is not None:
                variant, text = hints.header_text(kind, context.call_ref)
                response.headers["X-Treg-Hint-Text"] = text
            _capture_hint(request, context, kind, variant)
    except Exception:  # noqa: BLE001 - a fault here can only lose the hint header
        pass  # A fault here can only lose the header; the answer is already built.
    if routed := _routed_alternative(
            context, response.status_code, result_state=response.headers.get("X-Treg-Result-State")):
        response.headers["X-Treg-Routed-Tool"] = routed
    return response


def _routed_alternative(context, status: int, *, result_state: str | None = None,
                        availability_failure: bool = False) -> str | None:
    if not catalog_store.routed_discovery_on():
        return None
    endpoint_id = context.endpoint_id
    if not endpoint_id or endpoint_id.startswith("treg."):
        return None
    # A retired or split account can make a provider unavailable with a 409 or 410.
    if not (availability_failure or 200 <= status < 300 or status == 429 or status >= 500
            or result_state == "empty"):
        return None
    by_id = catalog_store.load().by_id
    capability = (by_id.get(endpoint_id) or {}).get("capability")
    route = by_id.get(f"treg.{capability}") if capability else None
    if route is None or endpoint_id not in (route.get("routed_children") or ()):
        return None
    return route["id"]


async def run_call_surface(rest: str, request: Request, caller: Caller, *, prefix: str, finish,
                           headers=None) -> Response:
    """One call through the whole call road: the caller's identity stashed for the refusal fallback,
    the context built from the raw request, `execute_call`, and the same bookkeeping on every exit.
    Every call surface (`/call/`, `/catalog/call/`, `/table/`) goes through here; only `finish`,
    which turns the answer into the HTTP response, differs. `finish(request, context, upstream,
    rest)` runs inside the same try, so a fault there is audited and released like any other.
    `headers`, when given, replaces the request's raw headers for the upstream call (`/table/` asks
    the provider for uncompressed bytes; a paid `/call/` drops its payment credential)."""
    enter_call(request, caller)
    # Faithful-relay: use the RAW request path, not Starlette's decoded path param. Decoding is
    # lossy — an encoded slash (`%2f`) in `rest` would become a real `/` and change the upstream
    # route (npm's scoped publish `PUT /@scope%2fname` 404s as `/@scope/name`). httpx preserves
    # valid percent-escapes, so the original bytes travel through to the upstream one-to-one.
    raw_path = request.scope.get("raw_path")
    if raw_path:
        _, sep, raw_rest = raw_path.decode("ascii", "replace").partition(prefix)
        if sep:
            rest = raw_rest
    relayed, client, options = call_request.split(request.headers.raw if headers is None else headers)
    call_input = CallInput(
        method=request.method,
        raw_rest=rest,
        raw_headers=relayed,
        query_items=tuple(request.query_params.multi_items()),
        raw_query=request.url.query or "",
        body=_HttpRequestBody(request),
        caller=CallerSnapshot.capture(caller),
        origin=call_request.origin(request),
        client=client,
        options=options,
        catalog_only=bool(getattr(request.state, "catalog_only", False)),
        surface="table" if prefix == "/table/" else None,
    )
    return await run_call_input(request, caller, call_input, finish=finish, rest=rest)


async def run_sponsored_call(rest: str, request: Request, caller: CallerSnapshot, sponsored: SponsoredCall,
                             *, client_ip: str, client_asn: str = "") -> Response:
    """One sponsored call (`CallInput.sponsored`), for the entry point that serves them: it reads
    `caller` and `sponsored` (`application.call.sponsored.read_sponsored_call`) and may keep both a
    minute, and it alone knows the caller's address. No exit writes a call record, and every failed
    exit logs one call error, an unexpected exception included, which answers in treg's error shape
    rather than as a bare 500. The team's flow control applies as `controls.TABLE` has it, and the
    review invitation does not. The call is stopped at
    `sponsored.deadline_s`, a 504, so it never outlasts the forward that brought it."""
    org_traffic.identify(request.scope, caller.org_id, enter=True, api_key_id=caller.api_key_id)
    request.state.call_unrecorded = True
    request.state.call_identity = (caller.org_id, caller.user.email)
    raw_path = request.scope.get("raw_path")
    if raw_path:
        _, sep, raw_rest = raw_path.decode("ascii", "replace").partition("/call/")
        if sep:
            rest = raw_rest
    relayed, client, options = call_request.split(request.headers.raw)
    call_input = CallInput(
        method=request.method,
        raw_rest=rest,
        raw_headers=relayed,
        query_items=tuple(request.query_params.multi_items()),
        raw_query=request.url.query or "",
        body=_HttpRequestBody(request),
        caller=caller,
        origin=Origin(ip=client_ip, asn=client_asn),
        client=client,
        options=options,
        sponsored=sponsored,
    )
    try:
        context = create_call_context(call_input)
    except CallFailure as exc:
        raise _translate_call_failure(exc) from exc
    request.state.call_ref = context.call_ref
    request.state.call_context = context
    deadline = asyncio.timeout(sponsored_call.deadline_s())
    slot = upstream = None
    streaming = False
    try:
        slot = await _admit_team_flow(controls.entry_of(call_input), caller.org_id, context.call_ref)
        async with deadline:
            upstream = await execute_call(context, request.app.state.http)
        if slot is not None:
            upstream.close = org_concurrency.cleanup_once(upstream.close)
        response = _http_upstream_response(upstream)
        for name in (*_INVITATION_HEADERS, "X-Treg-Routed-Tool"):
            del response.headers[name]
        if slot is not None:
            response = _LeasedStreamingResponse(response, slot, upstream.close)
            streaming = True
        return response
    except (org_concurrency.AdmissionRejected, org_flow_control.PauseRejected) as exc:
        call_errors.emit(exc.status_code, org_id=caller.org_id, call_ref=context.call_ref, road="catalog",
                         endpoint_id=context.endpoint_id, refused_by=_refusal_kind(exc.status_code),
                         failure=exc, answered=False)
        context.audited = True
        raise HTTPException(status_code=exc.status_code, detail=exc.detail,
                            headers={"Retry-After": str(exc.retry_after_s)}) from exc
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        failure = sponsored_call.past_deadline(context.endpoint_id)
        call_errors.emit(failure.status_code, org_id=caller.org_id, call_ref=context.call_ref, road="catalog",
                         endpoint_id=context.endpoint_id, provider=context.provider,
                         refused_by=None, failure=failure, answered=False)
        context.audited = True
        raise _translate_call_failure(failure) from exc
    except CallFailure as exc:
        if not context.audited:
            call_errors.emit(exc.status_code, org_id=caller.org_id, call_ref=context.call_ref,
                             road="catalog", endpoint_id=context.endpoint_id, provider=context.provider,
                             refused_by=_refusal_kind(exc.status_code), failure=exc, answered=False)
            context.audited = True
        raise _translate_call_failure(exc) from exc
    except Exception as exc:
        if answers_db_busy(exc):
            # The service's handler owns the typed 503, and the fallback its call error.
            raise
        _log.exception("event=sponsored_call_failed call_ref=%s", context.call_ref)
        await _stamp_call_exit(request, Response(status_code=500), 500, failure_kind="unexpected_exception")
        context.audited = True
        raise _translate_call_failure(sponsored_call.internal_error(context.endpoint_id)) from exc
    finally:
        request.state.call_audited = context.audited
        org_traffic.describe(request.scope, tool_name=context.tool_name,
                             endpoint_id=context.endpoint_id, replay_of=None,
                             provider=context.provider, credential_tier=context.credential_tier,
                             refused_by=context.refused_by)
        if slot is not None and not streaming:
            await slot.finish(upstream.close if upstream is not None else None)


async def _admit_team_flow(entry: Entry, org_id: int, call_ref: str) -> org_concurrency.Slot | None:
    """The team's flow control for a root call through `entry`, as `controls.TABLE` has it: the
    operator's pause, then one admission for its concurrency and rate limits. Returns the slot the
    caller releases, if one was taken."""
    pause, concurrency, rate = (controls.enforces(control, entry) for control in (
        Control.ORG_PAUSE, Control.ORG_CONCURRENCY, Control.ORG_RATE))
    if not (pause or concurrency or rate):
        return None
    snapshot = await org_flow_control.check(org_id, call_ref, pause=pause)
    if snapshot is None:
        return None
    return await org_concurrency.acquire(
        org_id, limit=snapshot.max_in_flight if concurrency else None, version=snapshot.version,
        rate_limit=snapshot.rate_limit if rate else None)


def enter_call(request: Request, caller: Caller) -> None:
    """Who is calling, stashed before anything can refuse: the root log and the refusal fallback."""
    org_traffic.identify(request.scope, caller.org_id, enter=True,
                         api_key_id=caller.api_key.id if caller.api_key else None)
    # Identity for the refusal fallback in `_mark_treg_own_errors`: a raise anywhere below (unknown
    # tool, deny rule, daily cap) leaves this handler without an audit row, and the exception handler
    # is the one place every such refusal passes through - but it has no Caller of its own.
    request.state.call_identity = (caller.org_id, caller.email)
    # The pin too: a pinned caller's history is filtered on it, and a refusal (403 on a pin
    # mismatch above all) is the row they most need to see while integrating.
    request.state.call_pins = dict(caller.membership.pinned_tags or {}) or None
    request.state.call_team_slug = caller.org.slug
    request.state.call_key = (
        caller.api_key.id if caller.api_key else None,
        caller.api_key.name if caller.api_key else None,
        caller.api_key.safe_prefix if caller.api_key else None,
    )


async def run_call_input(request: Request, caller: Caller, call_input: CallInput, *, finish,
                         rest: str) -> Response:
    """`run_call_surface` from an already built `CallInput`, after `enter_call`."""
    try:
        context = create_call_context(call_input)
    except CallFailure as exc:
        request.state.call_failure = exc
        raise _translate_call_failure(exc) from exc
    request.state.call_ref = context.call_ref
    request.state.call_context = context
    slot = None
    upstream = None
    streaming = False
    try:
        # Caller is trusted; every root HTTP/MCP call enters here, routing children do not.
        slot = await _admit_team_flow(controls.entry_of(call_input), caller.org_id, context.call_ref)
        upstream = await execute_call(context, request.app.state.http)
        if slot is not None:
            upstream.close = org_concurrency.cleanup_once(upstream.close)
        response = await finish(request, context, upstream, rest)
        if slot is not None and isinstance(response, StreamingResponse):
            response = _LeasedStreamingResponse(response, slot, upstream.close)
            streaming = True  # The ASGI response now owns cleanup and slot release.
        return response
    except (org_concurrency.AdmissionRejected, org_flow_control.PauseRejected) as exc:
        request.state.call_failure = exc
        raise HTTPException(status_code=exc.status_code, detail=exc.detail,
                            headers={"Retry-After": str(exc.retry_after_s)}) from exc
    except CallFailure as exc:
        request.state.call_failure = exc
        routed = (_routed_alternative(context, exc.status_code, availability_failure=True)
                  if exc.kind in _ROUTED_FALLBACK_FAILURE_KINDS else None)
        raise _translate_call_failure(exc, routed=routed) from exc
    except Exception as exc:
        if answers_db_busy(exc):
            # The application-wide handler owns the typed 503 and its db_pool event.
            raise
        # Starlette still owns the bare 500 response. Record the attempted call before re-raising so
        # this treg-owned failure is represented once in the same funnel as normal call outcomes.
        request.state.idem_claim = context.idempotency
        request.state.call_audited = context.audited
        request.state.call_cost_micro = context.cost_micro
        await _stamp_call_exit(
            request, Response(status_code=500), 500, failure_kind="unexpected_exception")
        context.idempotency = request.state.idem_claim
        context.audited = request.state.call_audited
        raise
    finally:
        request.state.idem_claim = context.idempotency
        request.state.call_audited = context.audited
        request.state.call_cost_micro = context.cost_micro
        org_traffic.describe(request.scope, tool_name=context.tool_name,
                             endpoint_id=context.endpoint_id, replay_of=context.replay_of,
                             provider=context.provider, credential_tier=context.credential_tier,
                             refused_by=context.refused_by)
        if slot is not None and not streaming:
            await slot.finish(upstream.close if upstream is not None else None)


@app.api_route(
    "/catalog/call/{rest:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
)
async def call_catalog_endpoint(
    rest: str,
    request: Request,
    caller: Caller = Depends(require_member),
):
    """Call one catalog endpoint through the same policy, billing, audit, and relay path as /call."""
    org_traffic.identify(request.scope, caller.org_id,
                         api_key_id=caller.api_key.id if caller.api_key else None)
    if not get_settings().claude_connector_enabled:
        raise HTTPException(status_code=404, detail="Claude catalog connector is not enabled")
    request.state.catalog_only = True
    return await call_tool(rest, request, caller)
