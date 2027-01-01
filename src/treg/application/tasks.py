"""`/tasks/{call_id}`: the task an async call started, read and followed for the team that made it.

The call runtime records the task when it relays the async answer (`CallTask`). A look at the task
is one ordinary poll on the call road (`application.call.run.run_call`), so its gates, credential,
hold, settle, audit row and owned-poll settlement are exactly a `/call/<poll endpoint>`'s; nothing
here can charge, refund or hold anything. The descriptor is read with `domain.asynctasks` only.
"""

from __future__ import annotations

import hashlib
import json
import math
import shlex
from dataclasses import dataclass, replace
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from .. import jsontext
from ..domain import asynctasks
from ..domain.governance.access import pinned_tag_predicates, restricted
from ..infra import org_traffic
from ..infra.db import session_maker
from ..models import CallTask, EndUser, EndUserJob
from ..timeutil import utcnow_naive
from .call.authorize import check_saved_access
from .call.evidence import _decompress_for_scan
from .call.run import CallRefused, CallResult, run_call
from .call.types import (FAILURE_KINDS, AuthorizationFailed, BytesBody, CallerSnapshot, CallInput, CallOptions, ClientInfo,
                         EmptyBody, Origin, UpstreamResponse)

MAX_POLL_ANSWER_BYTES = 8 * 1024 * 1024
DEFAULT_INTERVAL_S = 10.0
TIMED_OUT = "timed out while waiting for the async task"

_DEFAULT_ORIGIN = Origin()
_DEFAULT_CLIENT = ClientInfo()
_DEFAULT_OPTIONS = CallOptions()

_DROPPED_LOOK_HEADERS = frozenset({
    b"content-type", b"content-length", b"content-encoding", b"transfer-encoding", b"expect",
    b"accept-encoding", b"idempotency-key",
})


class TaskNotFound(Exception):
    pass


class TaskNotPollable(Exception):
    pass


@dataclass(frozen=True)
class TaskLook:
    view: dict
    call_ref: str | None
    stored_ref: str | None
    routed: bool
    refusal_kind: str | None = None
    refusal_retry_after_s: int | None = None
    refused: CallRefused | None = None

    @property
    def free_owned_poll(self) -> bool:
        """Only an owned poll on treg's key has a stored reference. Own-key costs are unknown."""
        return self.stored_ref is not None and (self.view.get("response") or {}).get("cost_micro") == 0


def is_cap_refusal(kind: str | None) -> bool:
    return (FAILURE_KINDS.get(kind or "", (None, None))[1] == "caller_balance_or_cap"
            or kind == "org_endpoint_quota_exceeded")


async def look(call_id: str, caller: CallerSnapshot, upstream_client: httpx.AsyncClient, *,
               relayed: tuple[tuple[bytes, bytes], ...] = (), origin: Origin = _DEFAULT_ORIGIN,
               client: ClientInfo = _DEFAULT_CLIENT, options: CallOptions = _DEFAULT_OPTIONS,
               traffic: org_traffic.Observation | None = None) -> TaskLook:
    """Follow the caller's task once, keeping the poll and snapshot references separate."""
    task = await find(call_id, caller, options.end_user)
    if task is None:
        raise TaskNotFound(call_id)
    if not pollable(task):
        raise TaskNotPollable(call_id)
    routed = task.submission_sha256 is None
    if expired(task):
        return TaskLook(expired_view(task), call_ref=None, stored_ref=None, routed=routed)

    poll = poll_input(task, relayed, caller, origin, client, options)

    async def finish(result: CallResult) -> TaskLook:
        raw, too_large = await read_poll_answer(result.answer)
        mk = result.context.marketplace
        cost_micro = result.context.cost_micro if mk is not None and (mk.metered or mk.free_owned_poll) else None
        stored_ref = mk.async_owner_call_id if mk is not None and mk.free_owned_poll else None
        if cost_micro is None and stored_ref is not None:
            cost_micro = 0
        view = poll_view(task, result.answer, raw, too_large, result.context.call_ref, cost_micro=cost_micro)
        return TaskLook(view, call_ref=result.context.call_ref, stored_ref=stored_ref, routed=routed)

    try:
        return await run_call(poll, upstream_client, exit_path=f"/tasks/{call_id}", traffic=traffic, finish=finish)
    except CallRefused as ended:
        failure = ended.failure
        delay = _retry_delay(getattr(failure, "retry_after_s", None))
        kind = getattr(failure, "kind", None)
        retryable = (failure.status_code == 429 or failure.status_code >= 500) and not is_cap_refusal(kind)
        view = refusal_view(task, failure.status_code, failure.detail, ended.call_ref,
                            retry_after_s=delay, retryable=retryable)
        return TaskLook(view, call_ref=ended.call_ref, stored_ref=None, routed=routed,
                        refusal_kind=kind, refusal_retry_after_s=delay, refused=ended)


async def find(call_id: str, caller: CallerSnapshot,
               end_user: str | None = None) -> CallTask | None:
    """The team's task for `call_id`; a pinned caller sees only tasks made under its pin, and a
    request for an end user only a task an answer gave to that end user."""
    async with session_maker() as db:
        row = (await db.execute(select(CallTask).where(
            CallTask.call_id == call_id, CallTask.org_id == caller.org_id,
            *pinned_tag_predicates(CallTask.tags, caller.membership.pinned_tags)))).scalar_one_or_none()
        if row is None or (end_user is not None and pollable(row)
                           and not await _gave_to(db, row, end_user)):
            return None
        if restricted(caller):
            poll = (row.descriptor or {}).get("poll") or {}
            target = poll.get("endpoint") or row.poll_url or row.endpoint_id
            try:
                query = ()
                if poll.get("endpoint") and pollable(row):
                    query, _ = asynctasks.poll_inputs(poll.get("param") or {}, row.task_id)
                await check_saved_access(caller, db, target, catalog_only=bool(poll.get("endpoint") or not row.poll_url),
                                         query=query, end_user=end_user is not None)
            except AuthorizationFailed:
                return None
        return row.model_copy()


async def _gave_to(db, task: CallTask, end_user: str) -> bool:
    poll = (task.descriptor or {}).get("poll") or {}
    return (await db.execute(select(EndUserJob.id).join(
        EndUser, EndUser.id == EndUserJob.end_user_id).where(
        EndUser.org_id == task.org_id, EndUser.external_id == end_user.strip(),
        EndUserJob.org_id == task.org_id, EndUserJob.kind == f"poll:{poll.get('endpoint')}",
        EndUserJob.resource_id == task.task_id).limit(1))).first() is not None


def same_submission(task: CallTask, body: bytes) -> bool:
    """The posted body is the answer treg relayed for the call (a routed record has no digest)."""
    return (task.submission_sha256 is None
            or hashlib.sha256(body).hexdigest() == task.submission_sha256)


def pollable(task: CallTask) -> bool:
    return task.task_id not in (None, "")


def expired(task: CallTask) -> bool:
    return asynctasks.expired(task.created_at, utcnow_naive(), task.descriptor)


def interval(descriptor: dict) -> float:
    return float(descriptor.get("interval") or DEFAULT_INTERVAL_S)


def _retry_delay(value: object) -> int | None:
    if isinstance(value, str):
        value = value.strip()
        if not (value.isascii() and value.isdigit()):
            return None
        value = float(value)
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, float) and value > 0 and math.isfinite(value):
        return math.ceil(value)
    return None


def retry_after(view: dict) -> str | None:
    """Whole seconds to wait before repeating a pending or transiently failed poll."""
    error = view.get("error") or {}
    limited = error.get("by") == "provider" and error.get("http_status") == 429
    if view["state"] == "pending" or error.get("retryable") or (limited and _retry_delay(view.get("retry_after"))):
        return str(max(1, math.ceil(view["retry_after"])))
    return None


def _resume(task: CallTask) -> str | None:
    """The `treg call` line that polls the task by hand, as the CLI has always printed it."""
    if not pollable(task):
        return None
    poll = (task.descriptor or {}).get("poll") or {}
    if poll.get("endpoint"):
        return asynctasks.poll_command(str(poll["endpoint"]), poll.get("param") or {}, task.task_id)
    if task.poll_url:
        return f"treg call {shlex.quote(task.poll_url)}"
    return None


def _base(task: CallTask) -> dict:
    descriptor = task.descriptor or {}
    return {
        "call_id": task.call_id, "endpoint_id": task.endpoint_id,
        "task_id": task.task_id,
        "task_shown": asynctasks.shown(task.task_id) if pollable(task) else None,
        "state": "pending", "status": None, "status_shown": None, "billed": None, "warning": None,
        "response": None,
        "result": None, "result_text": None, "result_url": None, "fetch": None, "fetch_command": None,
        "ttl_note": None,
        "resume": _resume(task),
        "retry_after": interval(descriptor),
        "max_wait": asynctasks.max_age(descriptor).total_seconds(),
        "error": None,
    }


def _error(view: dict, kind: str, message: str, **extra) -> dict:
    view["state"] = "error"
    view["error"] = {"kind": kind, "message": message, "http_status": None, "retryable": False,
                     "by": None} | extra
    return view


def _rendered(value: object) -> str | None:
    """How a path-mode result prints on a terminal: JSON for a container, else its text with any
    lone surrogate escaped so a UTF-8 stream can write it."""
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return jsontext.dumps(value)
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8")


def _terminal(task: CallTask, document: object, response: dict) -> dict:
    """One answer read with the descriptor: finished (with what to retrieve), failed, or pending."""
    descriptor = task.descriptor or {}
    rule = descriptor.get("status") or {}
    status = asynctasks.terminal_status(descriptor, document)
    view = _base(task) | {"status": status, "status_shown": asynctasks.shown(status),
                          "response": response}
    outcome = asynctasks.classify_terminal(descriptor, document)
    if outcome == "success":
        view["state"] = "succeeded"
        found = asynctasks.artifact(descriptor, document)
        result_rule = descriptor.get("result") or {}
        if result_rule.get("path"):
            view["result"] = found["result"]
            view["result_text"] = _rendered(found["result"])
            view["result_url"] = found["result_url"]
        elif found["fetch"] is None:
            value_from = (result_rule.get("fetch_param") or {}).get("value_from")
            return _error(view, "result_not_retrievable",
                          f"the terminal response has no {value_from!r} for result retrieval")
        else:
            view["fetch"] = found["fetch"]
            view["fetch_command"] = asynctasks.fetch_command(found["fetch"])
        view["ttl_note"] = found["ttl_note"]
        return view
    if outcome in ("failure", "billed_failure"):
        view["state"] = "failed"
        view["billed"] = outcome == "billed_failure"
        return view
    if status not in {str(item) for item in rule.get("progress", [])}:
        view["warning"] = f"unknown async status {asynctasks.shown(status)!r}; continuing to wait"
    return view


def _text(raw: bytes, content_type: str) -> str:
    charset = "utf-8"
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            charset = value.strip().strip('"')
    try:
        return raw.decode(charset, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def submission_view(task: CallTask, body: bytes) -> dict:
    """The first look, from the submission itself: no provider call. The answer may already be the
    finished one (`terminal_on_submission`) or name no task; otherwise the task is pending."""
    view = _base(task)
    if task.submission_sha256 is None:
        return view
    response = {"source": "submission", "http_status": None, "content_type": None,
                "body": _text(body, ""), "call_id": task.call_id, "cost_micro": None}
    try:
        document = json.loads(body)
    except ValueError:
        return _error(view, "submission_not_json", "the async submission response is not JSON")
    if asynctasks.answered_on_submission(task.descriptor, document) is not None:
        # The provider started no job: its answer is the terminal one, whatever id it carries.
        return _terminal(task, document, response)
    try:
        asynctasks.extract_submission(task.descriptor or {}, document)
    except asynctasks.ExtractionError as exc:
        view["response"] = response
        return _error(view, "submission_rejected", str(exc))
    if asynctasks.finished_on_submission(task.descriptor, document):
        return _terminal(task, document, response)
    if not pollable(task):
        view["response"] = response
        return _error(view, "submission_rejected",
                      "the provider did not accept the submission as a task")
    return view


def expired_view(task: CallTask) -> dict:
    return _error(_base(task), "expired", TIMED_OUT)


def poll_input(task: CallTask, headers: tuple[tuple[bytes, bytes], ...], caller: CallerSnapshot,
               origin: Origin, client: ClientInfo, options: CallOptions) -> CallInput:
    """The poll a look makes, as `treg call` would send it: the catalog poll endpoint with the task
    id (a path parameter is filled from the query), or the provider's own poll URL."""
    poll = (task.descriptor or {}).get("poll") or {}
    document = None
    if poll.get("endpoint"):
        target = str(poll["endpoint"])
        query, document = asynctasks.poll_inputs(poll.get("param") or {}, task.task_id)
    else:
        target, query = str(task.poll_url), ()
    kept = tuple((k, v) for k, v in headers
                 if k.lower() not in _DROPPED_LOOK_HEADERS | {b"content-type", b"content-length"})
    extra: tuple[tuple[bytes, bytes], ...] = ((b"accept-encoding", b"identity"),)
    body: object = EmptyBody()
    if document is not None:
        payload = json.dumps(document).encode()
        extra += ((b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()))
        body = BytesBody(payload)
    return CallInput(method="GET" if document is None else "POST", raw_rest=target,
                     raw_headers=kept + extra, query_items=query, raw_query=urlencode(query),
                     body=body, caller=caller, origin=origin, client=client, catalog_only=bool(poll.get("endpoint")),
                     options=replace(options, idempotency_key=None))


async def read_poll_answer(upstream: UpstreamResponse) -> tuple[bytes, bool]:
    """The poll's whole answer, at most MAX_POLL_ANSWER_BYTES; (bytes, too_large). Always closed."""
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in upstream.body_stream:
            size += len(chunk)
            if size > MAX_POLL_ANSWER_BYTES:
                return b"", True
            chunks.append(chunk)
    finally:
        await upstream.close()
    return b"".join(chunks), False


def _header(headers: tuple[tuple[bytes, bytes], ...], name: bytes) -> str:
    return next((v.decode("latin-1") for k, v in headers if k.lower() == name), "")


def poll_view(task: CallTask, upstream: UpstreamResponse, raw: bytes, too_large: bool,
              poll_call_id: str, *, cost_micro: int | None = None) -> dict:
    """A look's answer from the poll the call road made."""
    status = upstream.status
    content_type = _header(upstream.raw_headers, b"content-type")
    view = _base(task)
    if too_large:
        return _error(view, "poll_too_large",
                      f"the polling response is larger than {MAX_POLL_ANSWER_BYTES} bytes; "
                      "poll it by hand with the resume command")
    decoded = _decompress_for_scan(raw, _header(upstream.raw_headers, b"content-encoding"))
    response = {"source": "poll", "http_status": status, "content_type": content_type or None,
                "body": _text(decoded if decoded is not None else raw, content_type),
                "call_id": poll_call_id, "cost_micro": cost_micro}
    view["response"] = response
    if status >= 400:
        try:
            document = json.loads(decoded if decoded is not None else raw)
        except ValueError:
            document = None
        if asynctasks.is_pending_response(task.descriptor or {}, status, document):
            pending = str(task.descriptor["pending_response"]["equals"])
            view["status"] = pending
            view["status_shown"] = asynctasks.shown(pending)
            return view
        if delay := _retry_delay(_header(upstream.raw_headers, b"retry-after")):
            view["retry_after"] = delay
        return _error(view, "poll_failed", f"polling returned HTTP {status}", http_status=status,
                      retryable=status >= 500 or (status == 429 and delay is not None), by="provider")
    try:
        document = json.loads(decoded if decoded is not None else raw)
    except ValueError:
        return _error(view, "poll_not_json", "a polling response was not JSON")
    return _terminal(task, document, response)


def refusal_view(task: CallTask, status: int, detail: object, poll_call_id: str | None, *,
                 retry_after_s: int | None, retryable: bool) -> dict:
    """A look whose poll treg itself refused, reported as the poll's HTTP answer."""
    view = _base(task)
    if retry_after_s is not None:
        view["retry_after"] = retry_after_s
    view["response"] = {"source": "poll", "http_status": status, "content_type": "application/json",
                        "body": jsontext.dumps({"detail": detail}), "call_id": poll_call_id,
                        "cost_micro": None}
    return _error(view, "poll_failed", f"polling returned HTTP {status}", http_status=status,
                  retryable=retryable, by="treg")


def encode(view: dict) -> bytes:
    """The answer as JSON. A provider result holding NaN or infinity, which strict JSON cannot
    carry, is left out of `result`; `result_text` still shows it."""
    try:
        return jsontext.dumps_bytes(view, allow_nan=False, separators=(",", ":"))
    except ValueError:
        return jsontext.dumps_bytes(view | {"result": None}, separators=(",", ":"))
