"""HTTP adapters for the proxied call surface."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from .. import analytics, call_variant, user_notice
from ..application import agent_payments, callers, daily_free, referrals
from ..application.call import reserve as call_reserve
from ..application.call.access import catalog_endpoint_access as get_catalog_endpoint_access
from ..application.call.access import MAX_ACCESS_ENDPOINTS
from ..application.call.access import catalog_endpoints_access as get_catalog_endpoints_access
from ..application.catalog_reader import CatalogReader
from ..application.call.idempotency import (
    _release_idempotent_claim as release_idempotent_claim,
)
from ..application.call.resolve import (
    QueryValues,
    _may_have_body as may_have_body,
)
from ..application.call.run import (
    CallEnded,
    CallRefused,
    CallResult,
    answer_headers,
    record_unstarted,
    run_call,
)
from ..application.call.intake import (
    META_HEADER,
    CallMeta,
    _parse_call_meta as parse_call_meta,
)
from ..application.call.types import (
    CallerSnapshot,
    CallContext,
    CallFailure,
    CallInput,
    FinalizationState,
    Origin,
    SponsoredCall,
    UpstreamResponse,
)
from ..call_surface import split_call_path
from ..ids import new_id
from ..domain.governance import access as access_policy
from ..domain.governance import usage as usage_policy
from ..domain.identity import api_keys as managed_keys
from ..domain.identity.access import Caller, require_member
from ..infra.db import get_session
from ..infra import org_concurrency, org_traffic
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


class AnswerResponse(StreamingResponse):
    """The provider's answer, streamed. It is closed, and the team's slot given back with it, on
    every way out: the end of the body, an error, a disconnect, or a send that never started."""

    def __init__(self, upstream: UpstreamResponse) -> None:
        close = org_concurrency.cleanup_once(upstream.close)

        async def body_stream():
            completed = False
            try:
                async for chunk in upstream.body_stream:
                    yield chunk
                completed = True
            finally:
                # A normal stream closes from Starlette's background task after the final ASGI
                # body frame. Error, disconnect, and cancellation never reach that frame.
                if not completed:
                    await close()

        super().__init__(body_stream(), status_code=upstream.status, background=BackgroundTask(close))
        self.raw_headers = list(upstream.raw_headers)
        self._close = close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._close()


def _require_tool_use_http(caller: Caller, tool: Tool) -> None:
    try:
        access_policy.require_tool_use(caller, tool)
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
    headers = {**exc.headers, "X-Treg-Error-Code": exc.kind}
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


def _call_rest(request: Request) -> str:
    call_path = split_call_path(request.url.path)
    return call_path[1] if call_path else request.url.path.lstrip("/")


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
        if failure_kind:
            request.state.call_failure_kind = failure_kind
        record_unstarted(
            status_code, method=request.method, path=request.url.path, rest=_call_rest(request),
            client=call_request.split(request.headers.raw)[1], call_ref=call_ref, org_id=org_id,
            email=email, team_slug=getattr(request.state, "call_team_slug", ""),
            key=(key_id, key_name, key_prefix), pins=getattr(request.state, "call_pins", None),
            failure=getattr(request.state, "call_failure", None), failure_kind=failure_kind,
            refused_by=refused_by, audited=not getattr(request.state, "call_unrecorded", False))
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
    ones the team may call with `:free`, asked once the access reads are done; or
    `daily_free_unsupported`, why this request is offered none. With `daily_free` false, the access alone: the asker already
    holds the offers."""
    from .sponsored import callers_of   # sponsored imports this module
    return await endpoints_access(body.endpoint_ids, caller, CatalogReader.of_headers(request.headers, request.cookies),
                                  db, callers_of(request.app), offers=body.daily_free)


async def endpoints_access(endpoint_ids: list[str], caller: Caller, who_reads: CatalogReader, db: AsyncSession,
                           callers, *, offers: bool) -> dict:
    """`POST /catalog/endpoints/access`'s answer for `caller`, read as `who_reads`."""
    from .sponsored import remembered   # sponsored imports this module
    results = await get_catalog_endpoints_access(endpoint_ids=endpoint_ids, caller=caller, db=db)
    if not offers:
        return {"results": results}
    if why := daily_free.unsupported(who_reads, CallerSnapshot.capture(caller)):
        return {"results": results, "daily_free_unsupported": why}

    async def who():
        await db.close()
        return await remembered(who_reads, callers)
    offered = await daily_free.offers(endpoint_ids, who, who_reads)
    return {"results": results, **({"daily_free": offered.rows} if offered.rows else {})}


async def call_caller(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> CallerSnapshot:
    """`require_member` for the call road: a token's answer comes from `application.callers`."""
    if x_treg_token:
        return await callers.member(x_treg_token, x_treg_org)
    return CallerSnapshot.capture(await require_member(request, x_treg_token, x_treg_org, treg_session, db))


async def member_or_payer(
    request: Request,
    x_treg_token: str = Header(default=""),
    x_treg_org: str = Header(default=""),
    treg_session: str = Cookie(default=""),
    db: AsyncSession = Depends(get_session),
) -> CallerSnapshot | None:
    """`call_caller`, except that a `/call/` request carrying no treg credential at all (no
    token header, even an empty one, and no session cookie) returns None for the agent-payments
    path while that feature is on. Any credential, valid or not, takes the account path."""
    if (agent_payments.enabled() and "x-treg-token" not in request.headers
            and "treg_session" not in request.cookies):
        return None
    return await call_caller(request, x_treg_token, x_treg_org, treg_session, db)


@app.api_route(
    "/call/{rest:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def call_tool(
    rest: str,
    request: Request,
    caller: CallerSnapshot | None = Depends(member_or_payer),
):
    if caller is None:
        return await _paid_call(rest, request)
    try:
        return await run_call_surface(rest, request, caller, prefix="/call/", finish=_relay_answer)
    except HTTPException as exc:
        await _with_user_notice(exc, request, caller)
        raise


async def _with_user_notice(exc: HTTPException, request: Request, caller: CallerSnapshot) -> None:
    """The treg CLI prints a refusal's body as it comes, so its balance refusal carries the caller's
    referral offer first in `detail`. Only for the CLI's `treg/` User-Agent, never on an end user's
    behalf, and not while auto top-up is on."""
    detail = exc.detail
    if not (exc.status_code == 402 and isinstance(detail, dict)
            and detail.get("error") == "insufficient_balance" and not detail.get("autotopup_enabled")):
        return
    _relayed, client, options = call_request.split(request.headers.raw)
    if not client.user_agent.startswith("treg/") or client.name == "mcp" or options.end_user is not None:
        return
    if (offer := await referrals.share_offer_or_none(caller.user.id)) is not None:
        text, _ = user_notice.referral(offer, channel="cli", opening=user_notice.refusal_opening(detail))
        exc.detail = {"user_notice": text, **detail}
        analytics.capture(caller.email, "referral_offer_shown", {"surface": "cli", "tool": "call"},
                          groups={"team": caller.org.slug} if caller.org else None)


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
        response = await run_call_surface(rest, request, CallerSnapshot.capture(paid.caller), prefix="/call/",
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


async def _relay_answer(request: Request, result: CallResult) -> Response:
    """`/call/`'s ending: the provider's answer, streamed unchanged, with treg's guidance."""
    result.answer.raw_headers = await answer_headers(result)
    return AnswerResponse(result.answer)


def _raw_rest(request: Request, prefix: str, rest: str) -> str:
    """The rest of the RAW request path after `prefix`, not Starlette's decoded path param.
    Decoding is lossy: an encoded slash (`%2f`) would become a real `/` and change the upstream
    route (npm's scoped publish `PUT /@scope%2fname` 404s as `/@scope/name`). httpx preserves
    valid percent-escapes, so the original bytes reach the upstream one-to-one."""
    raw_path = request.scope.get("raw_path")
    if raw_path:
        _, sep, raw_rest = raw_path.decode("ascii", "replace").partition(prefix)
        if sep:
            return raw_rest
    return rest


async def run_call_surface(rest: str, request: Request, caller: CallerSnapshot, *, prefix: str, finish,
                           headers=None) -> Response:
    """One member's call from the request at a call surface (`/call/` or `/table/`);
    only `finish(request, result)`, which turns the answer into the HTTP response,
    differs. `headers`, when given, replaces the request's raw headers for the upstream call
    (`/table/` asks the provider for uncompressed bytes; a paid `/call/` drops its payment
    credential)."""
    enter_call(request, caller)
    rest = _raw_rest(request, prefix, rest)
    relayed, client, options = call_request.split(request.headers.raw if headers is None else headers)
    call_input = CallInput(
        method=request.method,
        raw_rest=rest,
        raw_headers=relayed,
        query_items=tuple(request.query_params.multi_items()),
        raw_query=request.url.query or "",
        body=_HttpRequestBody(request),
        caller=caller,
        origin=call_request.origin(request),
        client=client,
        options=options,
        surface="table" if prefix == "/table/" else None,
    )
    return await run_call_input(request, call_input, finish=finish)


async def run_sponsored_call(rest: str, request: Request, caller: CallerSnapshot, sponsored: SponsoredCall,
                             *, client_ip: str, client_asn: str = "") -> Response:
    """One sponsored call (`CallInput.sponsored`), for the entry point that serves them: it reads
    `caller` and `sponsored` (`application.call.sponsored.read_sponsored_call`) and may keep both a
    minute, and it alone knows the caller's address. No exit writes a call record, and every failed
    exit logs one call error; `run_call` stops it at `sponsored.deadline_s`, a 504, so it never
    outlasts the forward that brought it. The review invitation does not apply."""
    request.state.call_unrecorded = True
    request.state.call_identity = (caller.org_id, caller.user.email)
    relayed, client, options = call_request.split(request.headers.raw)
    call_input = CallInput(
        method=request.method,
        raw_rest=_raw_rest(request, "/call/", rest),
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
    return await run_call_input(request, call_input, finish=_sponsored_answer)


def _sponsored_outcome(context: CallContext) -> str:
    stage = "provider" if context.reached_provider else "resolved"
    return stage + ("-finalized" if context.finalization is FinalizationState.FINALIZED else "")


async def _sponsored_answer(request: Request, result: CallResult) -> Response:
    result.answer.raw_headers = await answer_headers(result, guidance=False)
    response = AnswerResponse(result.answer)
    if result.context.reached_provider:
        response.headers[call_variant.SPONSORED_OUTCOME] = _sponsored_outcome(result.context)
    return response


def enter_call(request: Request, caller: CallerSnapshot) -> None:
    """Who is calling, stashed before anything can refuse, for the refusal fallback in
    `_mark_treg_own_errors`: a raise before the call starts leaves no audit row, and the exception
    handler, which every such refusal passes through, has no Caller of its own."""
    request.state.call_identity = (caller.org_id, caller.email)
    # The pin too: a pinned caller's history is filtered on it, and a refusal (403 on a pin
    # mismatch above all) is the row they most need to see while integrating.
    request.state.call_pins = dict(caller.membership.pinned_tags or {}) or None
    request.state.call_team_slug = caller.org.slug
    request.state.call_key = (caller.api_key_id, caller.api_key_name, caller.api_key_prefix)


def note_call_exit(request: Request, exc: CallEnded) -> None:
    request.state.call_ref = exc.call_ref
    request.state.call_cost_micro = exc.cost_micro
    request.state.call_audited = True
    request.state.idem_claim = None
    if exc.failure_kind:
        request.state.call_failure_kind = exc.failure_kind


async def run_call_input(request: Request, call_input: CallInput, *, finish) -> Response:
    """`run_call` for an HTTP request: `finish(request, result)` makes the response, and an exit
    without an answer, already recorded, becomes the exception its handler answers."""
    async def respond(result: CallResult) -> Response:
        request.state.call_ref = result.context.call_ref
        return await finish(request, result)

    try:
        return await run_call(call_input, request.app.state.http, exit_path=request.url.path,
                              traffic=org_traffic.of(request.scope), finish=respond)
    except CallEnded as exc:
        note_call_exit(request, exc)
        if not isinstance(exc, CallRefused):
            # Saturation answers from its own handler, a crash as Starlette's bare 500.
            raise exc.__cause__ from None
        failure = exc.failure
        if isinstance(failure, CallFailure):
            refusal = _translate_call_failure(failure, routed=exc.routed_tool)
            if (call_input.sponsored is not None and call_input.client.name == "mcp"
                    and (context := exc.alternative_context())
                    and context.endpoint_id == call_input.raw_rest):
                refusal.headers[call_variant.SPONSORED_OUTCOME] = _sponsored_outcome(context)
            raise refusal from failure
        raise HTTPException(status_code=failure.status_code, detail=failure.detail,
                            headers={"Retry-After": str(failure.retry_after_s)}) from failure
