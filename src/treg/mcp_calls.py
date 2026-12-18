"""The call entry of the calls treg makes in process: MCP's call tools (`call`) and a hub tool's
check run (`call_as`). A call's request runs on the call road (`application.call.run`) directly, as
the caller its credential proves or its entry resolved, from the address of the request that asked
for it, with the attribution its entry gives it. The request's headers and body reach the provider
and may ask for routing; they never speak for the caller or for treg, because nothing here reads
identity, origin or attribution from them.

The answer comes back as the `httpx.Response` `/call/` would have sent, which is what the tools
render, with what the road learned about the call (`Reply.outcome`)."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qsl, unquote

import httpx
from fastapi import HTTPException

from . import analytics, call_variant
from .application.call.run import (
    CallCrashed,
    CallEnded,
    CallRefused,
    CallResult,
    CallSaturated,
    answer_headers,
    record_unstarted,
    run_call,
)
from .application.call.types import (
    CallerSnapshot,
    CallContext,
    CallFailure,
    CallInput,
    CallOptions,
    ClientInfo,
    FinalizationState,
    Origin,
)
from .bootstrap_handlers import SATURATED, SATURATED_HEADERS, capture_call_intake_failure, token_refusal
from .config import get_settings
from .domain.identity import api_keys as managed_keys
from .domain.identity.access import require_member
from .ids import new_id
from .infra import org_traffic
from .infra.db import answers_db_busy, session_maker
from .routers import call_request, sponsored_forward
from .routers.call import _translate_call_failure

_RELAYED_FROM_FORWARD = frozenset({b"content-encoding", b"content-length", b"transfer-encoding",
                                  call_variant.SPONSORED_OUTCOME.encode()})


class _NeverSent(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise RuntimeError("an MCP call request is built here and run on the call road, never sent")


# Builds each call's request exactly as an HTTP client would send it (the default headers, the
# query, the JSON, form or multipart body), so the provider receives what it always has.
REQUESTS = httpx.AsyncClient(base_url="http://treg.internal", transport=_NeverSent())


@dataclass
class Reply:
    response: httpx.Response
    # What the road learned about the call that its answer does not say.
    outcome: dict[str, Any] = field(default_factory=dict)


class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def stream(self):
        if self._data:
            yield self._data

    async def read(self) -> bytes:
        return self._data

    async def read_at_most(self, limit: int) -> bytes | None:
        return self._data if len(self._data) <= limit else None


async def call(request: httpx.Request, *, credential: str, org: str, client: ClientInfo,
               end_user: str | None, origin: Origin, catalog_only: bool, app: Any,
               variant: str | None = None, routed_async_wait_budget_s: float | None = None) -> Reply:
    """Run `request`, a `/call/<rest>` or `/catalog/call/<rest>` request built by `REQUESTS`, on
    the running `app`, as the member `credential` and `org` resolve to. `client` and `end_user` are
    MCP's own: the request's headers never set them, past the user agent the provider receives.
    `variant` is the call variant the caller asked for, read from the endpoint id the caller wrote
    and stripped from `request` (`call_variant.split`); a sponsored one goes to the sponsored
    service instead."""
    async def run(call: _Call) -> tuple[Reply, str | None]:
        if variant is not None:
            reply = await _sponsored(call.method, call.rest, call.query, call.relayed, call.body,
                                     credential=credential, org=org, client=call.client, options=call.options,
                                     origin=origin, app=app)
            return reply, reply.outcome.get("forward_refusal")
        return await _member_call(call, credential=credential, org=org, origin=origin, catalog_only=catalog_only,
                                  http=app.state.http, routed_async_wait_budget_s=routed_async_wait_budget_s)
    return await _run(request, run, client=client, end_user=end_user, catalog_only=catalog_only)


async def call_as(request: httpx.Request, caller: CallerSnapshot, *, client: ClientInfo,
                  origin: Origin, app: Any) -> Reply:
    """Run `request`, a `/call/<rest>` request built by `REQUESTS` that names no call variant, on
    the running `app`, as `caller`, whom its entry resolved itself (a hub tool's check run, as its
    maker)."""
    async def run(call: _Call) -> tuple[Reply, str | None]:
        return await _caller_call(call, caller, origin=origin, catalog_only=False, http=app.state.http)
    return await _run(request, run, client=client, end_user=None, catalog_only=False)


@dataclass(frozen=True)
class _Call:
    method: str
    rest: str
    query: bytes
    relayed: tuple[tuple[bytes, bytes], ...]
    body: bytes
    client: ClientInfo
    options: CallOptions
    traffic: org_traffic.Observation

    def path(self, catalog_only: bool) -> str:
        return ("/catalog/call/" if catalog_only else "/call/") + unquote(self.rest)


async def _run(request: httpx.Request, run, *, client: ClientInfo, end_user: str | None,
               catalog_only: bool) -> Reply:
    prefix = "/catalog/call/" if catalog_only else "/call/"
    raw_path, _, _ = request.url.raw_path.decode("ascii").partition("?")
    relayed, _, options = call_request.split(request.headers.raw)
    surface = "catalog_call" if catalog_only else "call"
    traffic = org_traffic.adapter_call(surface, request.method)
    status, outcome, call_ref, failure_kind = None, "completed", None, None
    try:
        reply, failure_kind = await run(_Call(
            method=request.method, rest=raw_path[len(prefix):], query=request.url.query,
            relayed=relayed, body=await request.aread(),
            # What the provider's edge sees, as on `/call/`.
            client=replace(client, user_agent=request.headers.get("user-agent", "")),
            options=replace(options, end_user=end_user), traffic=traffic))
        status, call_ref = reply.response.status_code, reply.response.headers.get("x-treg-call-id")
        return reply
    except CallCrashed as crashed:
        status, outcome, call_ref, failure_kind = 500, "error", crashed.call_ref, crashed.failure_kind
        raise crashed.__cause__ from None
    except Exception:
        status, outcome = 500, "error"
        raise
    except BaseException:
        outcome = "cancelled"
        raise
    finally:
        traffic.finish(status, outcome, call_ref=call_ref, failure_kind=failure_kind)


async def _member_call(call: _Call, *, credential: str, org: str, origin: Origin, catalog_only: bool,
                       http: httpx.AsyncClient, routed_async_wait_budget_s: float | None = None) -> tuple[Reply, str | None]:
    """A call as the member the credential proves, on the call road; with the failure kind its
    traffic log names. Raises `CallCrashed` for an exception treg did not expect."""
    path = call.path(catalog_only)
    if catalog_only and not get_settings().claude_connector_enabled:
        return _unstarted(404, "Claude catalog connector is not enabled", method=call.method, path=path,
                          rest=call.rest, client=call.client), None
    try:
        async with session_maker() as db:
            member = await require_member(None, credential, org, "", db)
    except HTTPException as exc:
        key_prefix = managed_keys.refused_credential_label(credential) if exc.status_code == 401 else None
        return _unstarted(exc.status_code, exc.detail, method=call.method, path=path, rest=call.rest,
                          client=call.client, headers=exc.headers, key_prefix=key_prefix), None
    except Exception as exc:
        if not answers_db_busy(exc):
            raise
        return _intake_saturated(exc, call, catalog_only)
    if routed_async_wait_budget_s is not None:
        call = replace(call, options=replace(call.options, routed_async_wait_budget_s=routed_async_wait_budget_s))
    return await _caller_call(call, CallerSnapshot.capture(member), origin=origin, catalog_only=catalog_only,
                              http=http)


def _intake_saturated(exc: Exception, call: _Call, catalog_only: bool) -> tuple[Reply, str]:
    capture_call_intake_failure(call.method, call.client, surface=call.traffic.surface)
    analytics.capture_fault(exc, component="db_pool")
    return _unstarted(503, None, method=call.method, path=call.path(catalog_only),
                      rest=call.rest, client=call.client), "db_pool"


async def intake_saturated(request: httpx.Request, exc: Exception, *, client: ClientInfo, catalog_only: bool) -> Reply:
    """Record a connection refusal during MCP grant or team resolution just like one at membership."""
    async def run(call: _Call) -> tuple[Reply, str]:
        return _intake_saturated(exc, call, catalog_only)
    return await _run(request, run, client=client, end_user=None, catalog_only=catalog_only)


async def _caller_call(call: _Call, caller: CallerSnapshot, *, origin: Origin, catalog_only: bool,
                       http: httpx.AsyncClient) -> tuple[Reply, str | None]:
    """A call as `caller`, on the call road; with the failure kind its traffic log names. Raises
    `CallCrashed` for an exception treg did not expect."""
    call_input = CallInput(
        method=call.method, raw_rest=call.rest, raw_headers=call.relayed,
        query_items=tuple(parse_qsl(call.query.decode("latin-1"), keep_blank_values=True)),
        raw_query=call.query.decode("latin-1"), body=_Body(call.body), caller=caller,
        origin=origin, client=call.client, options=call.options, catalog_only=catalog_only)
    try:
        return await run_call(call_input, http, exit_path=call.path(catalog_only), traffic=call.traffic,
                              finish=_answered), None
    except (CallRefused, CallSaturated) as ended:
        return _ended(ended), ended.failure_kind


def _routed_outcome(context: CallContext | None) -> dict[str, int | bool | None]:
    if context is None or context.route_summary is None:
        return {}
    return {
        "routed_attempts": context.routed_attempts,
        "routed_async_polls": context.routed_async_polls,
        "routed_budget_exhausted": context.routed_budget_exhausted,
        "routed_hit": context.route_summary.get("hit"),
    }


async def _answered(result: CallResult) -> Reply:
    answer = result.answer
    try:
        content = b"".join([chunk async for chunk in answer.body_stream])
    finally:
        await answer.close()
    context = result.context
    response = httpx.Response(answer.status, headers=list(await answer_headers(result)), content=content)
    return Reply(response, _call_outcome(context))


def _call_outcome(context: CallContext) -> dict[str, Any]:
    return {
        "resolved_endpoint_id": context.endpoint_id if context.target is None else None,
        "capability_pinned": bool(context.marketplace and context.marketplace.capability_pinned),
        "reached_provider": bool(context.reached_provider),
        "finalized": context.finalization is FinalizationState.FINALIZED,
        "own_tool_names": context.own_tool_names,
        **_routed_outcome(context),
    }


def _ended(ended: CallEnded) -> Reply:
    receipt = {"X-Treg-Call-Id": ended.call_ref}
    if ended.cost_micro is not None:
        receipt["X-Treg-Cost-Micro"] = str(ended.cost_micro)
    if isinstance(ended, CallSaturated):
        analytics.capture_fault(ended.__cause__, component="db_pool")
        return Reply(httpx.Response(503, json=SATURATED, headers={**SATURATED_HEADERS, **receipt}),
                     {"local_saturated": True, **_routed_outcome(ended.context)})
    assert isinstance(ended, CallRefused)
    failure = ended.failure
    if isinstance(failure, CallFailure):
        refusal = _translate_call_failure(failure, routed=ended.routed_tool)
        headers = dict(refusal.headers or {})
    else:
        headers = {"Retry-After": str(failure.retry_after_s)}
    if context := ended.alternative_context():
        outcome = _call_outcome(context)
    else:
        outcome = {"own_tool_names": ended.context.own_tool_names} if ended.context is not None else {}
        outcome.update(_routed_outcome(ended.context))
    return Reply(httpx.Response(failure.status_code, json={"detail": failure.detail},
                                headers={**headers, "X-Treg-Error": "1", **receipt}), outcome)


def _unstarted(status: int, detail: Any, *, method: str, path: str, rest: str, client: ClientInfo,
               headers: dict[str, str] | None = None, key_prefix: str | None = None) -> Reply:
    """A call refused before it started, answered and recorded as `/call/` does it; with no
    `detail`, because treg's database refused a connection."""
    call_ref = new_id()
    record_unstarted(status, method=method, path=path, rest=rest, client=client, call_ref=call_ref,
                     key=(None, None, key_prefix))
    receipt = {"X-Treg-Call-Id": call_ref}
    if detail is None:
        return Reply(httpx.Response(503, json=SATURATED, headers={**SATURATED_HEADERS, **receipt}),
                     {"local_saturated": True})
    headers = dict(headers or {})
    body = token_refusal(detail) if status == 401 else None
    if body is not None:
        headers["X-Treg-Error-Code"] = detail.replace(" ", "_")
    return Reply(httpx.Response(status, json=body or {"detail": detail},
                                headers={**headers, "X-Treg-Error": "1", **receipt}))


async def _sponsored(method: str, endpoint_id: str, query: bytes, relayed, body: bytes, *, credential: str,
                     org: str, client: ClientInfo, options, origin: Origin, app: Any) -> Reply:
    """The answer to a sponsored call of `endpoint_id`, sent to the sponsored service through the
    running `app`'s forward as `/call/` sends it and read whole."""
    auth = [(b"X-Treg-Token", credential.encode())] + ([(b"X-Treg-Org", org.encode())] if org else [])
    headers = [*relayed, *auth, *call_request.headers_of(client, options)]
    try:
        answer = await sponsored_forward.forward(app, method, endpoint_id, query,
                                                 headers, body or None, origin)
    except sponsored_forward.Refused as refused:
        return _refused_forward(refused)
    try:
        content = await answer.aread()
    finally:
        await answer.aclose()
    kept = [(name, value) for name, value in answer.headers.raw if name.lower() not in _RELAYED_FROM_FORWARD]
    signal = answer.headers.get(call_variant.SPONSORED_OUTCOME)
    outcome = {}
    if signal == "db_pool" and answer.status_code == 503:
        outcome["local_saturated"] = True
    elif signal in ("provider", "provider-finalized", "resolved", "resolved-finalized"):
        outcome = {"resolved_endpoint_id": endpoint_id, "reached_provider": signal.startswith("provider"),
                   "finalized": signal.endswith("-finalized"), "capability_pinned": False,
                   "own_tool_names": frozenset()}
    return Reply(httpx.Response(answer.status_code, headers=kept, content=content), outcome)


def _refused_forward(refused: sponsored_forward.Refused) -> Reply:
    return Reply(httpx.Response(refused.status, json=refused.body(), headers=refused.headers()),
                 {"forward_refusal": refused.kind})
