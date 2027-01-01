"""The call entry of the calls treg makes in process: MCP's call tools (`call`) and a hub tool's
check run (`call_as`). A call's request runs on the call road (`application.call.run`) directly, as
the caller its credential proves or its entry resolved, from the address of the request that asked
for it, with the attribution its entry gives it. The request's headers and body reach the provider
and may ask for routing; they never speak for the caller or for treg, because nothing here reads
identity, origin or attribution from them.

The reply carries the HTTP status and headers, the body or drained file size, and what the
road learned about the call (`Reply.outcome`)."""
from __future__ import annotations

import codecs
from collections.abc import Awaitable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any
from urllib.parse import parse_qsl, unquote

import httpx
from fastapi import HTTPException

from . import analytics, call_variant
from .application import callers
from .application import media as media_app
from .application.call.settle import _buffer_limit, _truncated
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
    GatewayFailed,
    Origin,
)
from .bootstrap_handlers import SATURATED, SATURATED_HEADERS, capture_call_intake_failure, token_refusal
from .domain.identity import api_keys as managed_keys
from .ids import new_id
from .infra import org_traffic
from .infra.db import answers_db_busy
from .models import Media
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
    binary_size: int | None = None
    answer_copy: Awaitable[Media | None] | None = None
    files_org_id: int | None = None
    files_provider: str | None = None
    replay_org_id: int | None = None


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
               end_user: str | None, origin: Origin, app: Any,
               audio_limit: int = 0, variant: str | None = None, routed_async_wait_budget_s: float | None = None) -> Reply:
    """Run `request`, a `/call/<rest>` request built by `REQUESTS`, on
    the running `app`, as the member `credential` and `org` resolve to. `client` and `end_user` are
    MCP's own: the request's headers never set them, past the user agent the provider receives.
    `variant` is the call variant the caller asked for, read from the endpoint id the caller wrote
    and stripped from `request` (`call_variant.split`); a sponsored one goes to the sponsored
    service instead."""
    async def run(call: _Call) -> tuple[Reply, str | None]:
        if variant is not None:
            reply = await _sponsored(call.method, call.rest, call.query, call.relayed, call.body,
                                     credential=credential, org=org, client=call.client, options=call.options,
                                     origin=origin, app=app, audio_limit=audio_limit)
            return reply, reply.outcome.get("forward_refusal")
        return await _member_call(call, credential=credential, org=org, origin=origin,
                                  http=app.state.http, audio_limit=audio_limit,
                                  routed_async_wait_budget_s=routed_async_wait_budget_s)
    return await _run(request, run, client=client, end_user=end_user)


async def call_as(request: httpx.Request, caller: CallerSnapshot, *, client: ClientInfo,
                  origin: Origin, app: Any) -> Reply:
    """Run `request`, a `/call/<rest>` request built by `REQUESTS` that names no call variant, on
    the running `app`, as `caller`, whom its entry resolved itself (a hub tool's check run, as its
    maker)."""
    async def run(call: _Call) -> tuple[Reply, str | None]:
        return await _caller_call(call, caller, origin=origin, http=app.state.http)
    return await _run(request, run, client=client, end_user=None)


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

    @property
    def path(self) -> str:
        return "/call/" + unquote(self.rest)


async def _run(request: httpx.Request, run, *, client: ClientInfo, end_user: str | None) -> Reply:
    raw_path, _, _ = request.url.raw_path.decode("ascii").partition("?")
    relayed, _, options = call_request.split(request.headers.raw)
    traffic = org_traffic.adapter_call("call", request.method)
    status, outcome, call_ref, failure_kind = None, "completed", None, None
    try:
        reply, failure_kind = await run(_Call(
            method=request.method, rest=raw_path.removeprefix("/call/"), query=request.url.query,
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


async def _member_call(call: _Call, *, credential: str, org: str, origin: Origin,
                       http: httpx.AsyncClient, audio_limit: int,
                       routed_async_wait_budget_s: float | None = None) -> tuple[Reply, str | None]:
    """A call as the member the credential proves, on the call road; with the failure kind its
    traffic log names. Raises `CallCrashed` for an exception treg did not expect."""
    path = call.path
    try:
        caller = await callers.member(credential, org)
    except HTTPException as exc:
        key_prefix = managed_keys.refused_credential_label(credential) if exc.status_code == 401 else None
        return _unstarted(exc.status_code, exc.detail, method=call.method, path=path, rest=call.rest,
                          client=call.client, headers=exc.headers, key_prefix=key_prefix), None
    except Exception as exc:
        if not answers_db_busy(exc):
            raise
        return _intake_saturated(exc, call)
    if routed_async_wait_budget_s is not None:
        call = replace(call, options=replace(call.options, routed_async_wait_budget_s=routed_async_wait_budget_s))
    return await _caller_call(call, caller, origin=origin, http=http, audio_limit=audio_limit)


def _intake_saturated(exc: Exception, call: _Call) -> tuple[Reply, str]:
    capture_call_intake_failure(call.method, call.client, surface=call.traffic.surface)
    analytics.capture_fault(exc, component="db_pool")
    return _unstarted(503, None, method=call.method, path=call.path,
                      rest=call.rest, client=call.client), "db_pool"


async def intake_saturated(request: httpx.Request, exc: Exception, *, client: ClientInfo) -> Reply:
    """Record a connection refusal during MCP grant or team resolution just like one at membership."""
    async def run(call: _Call) -> tuple[Reply, str]:
        return _intake_saturated(exc, call)
    return await _run(request, run, client=client, end_user=None)


async def _caller_call(call: _Call, caller: CallerSnapshot, *, origin: Origin,
                       http: httpx.AsyncClient, audio_limit: int | None = None) -> tuple[Reply, str | None]:
    """A call as `caller`, on the call road; with the failure kind its traffic log names. Raises
    `CallCrashed` for an exception treg did not expect."""
    call_input = CallInput(
        method=call.method, raw_rest=call.rest, raw_headers=call.relayed,
        query_items=tuple(parse_qsl(call.query.decode("latin-1"), keep_blank_values=True)),
        raw_query=call.query.decode("latin-1"), body=_Body(call.body), caller=caller,
        origin=origin, client=call.client, options=call.options)
    try:
        return await run_call(call_input, http, exit_path=call.path, traffic=call.traffic,
                              finish=partial(_answered, audio_limit=audio_limit)), None
    except (CallRefused, CallSaturated) as ended:
        return _ended(ended), ended.failure_kind


def _routed_outcome(context: CallContext | None) -> dict[str, int | bool | str | None]:
    if context is None or context.route_summary is None:
        return {}
    return {
        "routed_attempts": context.routed_attempts,
        "routed_async_polls": context.routed_async_polls,
        "routed_final_async_polls": context.routed_final_async_polls,
        "routed_async_skipped_budget": context.routed_async_skipped_budget,
        "routed_budget_exhausted": context.routed_budget_exhausted,
        "routed_check_pending": context.routed_check_pending,
        "routed_check_reason": context.routed_check_reason,
        "routed_hit": context.route_summary.get("hit"),
    }


def binary_mime(mime: str) -> bool:
    return (mime.startswith(("image/", "audio/", "video/")) and not mime.endswith(("+xml", "+json"))
            or mime in {"application/octet-stream", "application/pdf", "application/zip", "application/gzip"})


async def _read_content(stream, status: int, headers: httpx.Headers, audio_limit: int | None,
                        *, free_stream: bool = False) -> tuple[bytes, int | None]:
    mime = headers.get("content-type", "").partition(";")[0].strip().lower()
    binary = audio_limit is not None and 200 <= status < 300 and binary_mime(mime)
    limit = audio_limit if mime.startswith("audio/") else 0
    decoder = codecs.getincrementaldecoder("utf-8")() if free_stream and not mime else None
    size, chunks = 0, []
    async for chunk in stream:
        size += len(chunk)
        if free_stream and size > media_app.ANSWER_MAX_BYTES:
            raise _buffer_limit("File exceeds the MCP download limit. Fetch it with the CLI or HTTP")
        if decoder and not binary:
            try:
                decoder.decode(chunk)
            except UnicodeDecodeError:
                binary = True
        if binary and size > limit:
            chunks.clear()
        else:
            chunks.append(chunk)
    return (b"".join(chunks) if chunks else b""), size if binary and size else None


async def _answered(result: CallResult, *, audio_limit: int | None = 0) -> Reply:
    answer, context = result.answer, result.context
    free_stream = audio_limit is not None and context.streaming_free_result
    keep_buffer = context.answer_files_allowed and context.answer_copy is None and answer.spool is None
    try:
        content, binary_size = await _read_content(
            answer.body_stream, answer.status, httpx.Headers(answer.raw_headers), None if keep_buffer else audio_limit,
            free_stream=free_stream)
        if (binary_size is not None or free_stream) and _truncated(answer, binary_size or len(content)):
            raise GatewayFailed("stream_interrupted", status_code=502, detail="Incomplete file. Use the CLI or HTTP.")
    except (httpx.TransportError, OSError) as exc:
        raise GatewayFailed("stream_interrupted", status_code=502, detail="Incomplete response.") from exc
    finally:
        await answer.close()
    response = httpx.Response(answer.status, headers=list(await answer_headers(result)), content=content)
    caller = context.input.caller
    replay = (context.replay_of and audio_limit is not None and context.input.options.end_user is None
              and caller.org.archive_opt_out_at is None)
    return Reply(response, _call_outcome(context), binary_size=binary_size, answer_copy=context.answer_copy,
                 files_org_id=caller.org_id if context.answer_files_allowed else None,
                 files_provider=context.provider, replay_org_id=caller.org_id if replay else None)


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
                     org: str, client: ClientInfo, options, origin: Origin, app: Any, audio_limit: int) -> Reply:
    """The answer to a sponsored call of `endpoint_id`, sent to the sponsored service through the
    running `app`'s forward as `/call/` sends it."""
    auth = [(b"X-Treg-Token", credential.encode())] + ([(b"X-Treg-Org", org.encode())] if org else [])
    headers = [*relayed, *auth, *call_request.headers_of(client, options)]
    try:
        answer = await sponsored_forward.forward(app, method, endpoint_id, query,
                                                 headers, body or None, origin)
    except sponsored_forward.Refused as refused:
        return _refused_forward(refused)
    try:
        content, binary_size = await _read_content(answer.aiter_bytes(), answer.status_code, answer.headers, audio_limit)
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
    return Reply(httpx.Response(answer.status_code, headers=kept, content=content), outcome, binary_size=binary_size)


def _refused_forward(refused: sponsored_forward.Refused) -> Reply:
    return Reply(httpx.Response(refused.status, json=refused.body(), headers=refused.headers()),
                 {"forward_refusal": refused.kind})
