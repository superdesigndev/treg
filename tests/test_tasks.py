"""`/tasks/{call_id}`: the task an async call started, read and polled for the team that made it."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import gzip
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlmodel import select

from conftest import verified_signup
from test_asynctasks import EP, _response, replicate_platform  # noqa: F401
from test_bounceban_async import (  # noqa: F401
    TASK, VERIFYING, Upstream, _finished, bounceban_on, fast_polls,
)

from treg import archive, audit
from treg.application import tasks as tasks_app
from treg.application.call import route as call_route
from treg.application.call import run as call_run
from treg.application.call import service as call_service
from treg.application.call.types import CallFailure, UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord, CallRecord, CallTask, Hold, LedgerEntry

SUBMISSION = {"input": {"prompt": "A red kite over a beach.", "num_outputs": 1,
                        "aspect_ratio": "1:1", "output_format": "webp"}}


class Script:
    """A provider: the submission answer first, then each poll's answer (the last repeats)."""

    def __init__(self, submission: UpstreamResponse | dict, *polls: dict | tuple[int, object], poll_headers=()):
        self.submission = submission
        self.poll_headers = poll_headers
        self.polls = list(polls)
        self.seen: list[tuple[str, dict]] = []

    async def __call__(self, request, upstream_url, tool, secrets, client, **kwargs):
        if before := kwargs.get("before_outbound"):
            await before()
        headers = {k.decode().lower(): v.decode() for k, v in request.raw_headers}
        self.seen.append((upstream_url, headers))
        if len(self.seen) == 1:
            return (self.submission if isinstance(self.submission, UpstreamResponse)
                    else _response(201, self.submission))
        answer = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        status, document = answer if isinstance(answer, tuple) else (200, answer)
        response = _response(status, document)
        response.raw_headers += self.poll_headers
        return response


def _descriptor(**changes) -> dict:
    return copy.deepcopy(catalog_store.load().by_id[EP]["async"]) | changes


@pytest.fixture
def descriptor(monkeypatch):
    """Replace EP's async descriptor for one test, in a catalog of its own: a loaded catalog keeps
    what it worked out from its rows (`async_references`)."""
    def use(**changes) -> dict:
        value, catalog = _descriptor(**changes), catalog_store.load()
        row = {**catalog.by_id[EP], "async": value}
        monkeypatch.setattr(catalog_store, "_CACHE", dataclasses.replace(
            catalog, by_id={**catalog.by_id, EP: row},
            endpoints=[row if e["id"] == EP else e for e in catalog.endpoints]))
        return value
    return use


async def _submit(clients: AsyncClient, monkeypatch, script: Script):
    monkeypatch.setattr(call_service, "relay", script)
    submitted = await clients.post(f"/call/{EP}", json=SUBMISSION)
    assert submitted.status_code in (200, 201), submitted.text
    return submitted


async def _entries(call_id: str) -> list[str]:
    async with session_maker() as db:
        return sorted(e.kind for e in (await db.execute(select(LedgerEntry).where(
            LedgerEntry.call_id == call_id))).scalars().all())


async def test_a_platform_task_is_read_polled_and_settled_once(
    clients: AsyncClient, monkeypatch, replicate_platform,
):
    script = Script({"id": "t1", "status": "starting"},
                    {"id": "t1", "status": "processing"},
                    {"id": "t1", "status": "succeeded", "output": ["https://example.invalid/a.png"]})
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        row = await db.get(CallTask, call_id)
    assert (row.task_id, row.endpoint_id, row.poll_url) == ("t1", EP, None)

    first = await clients.post(f"/tasks/{call_id}", content=submitted.content)
    assert first.status_code == 200, first.text
    view = first.json()
    assert view["state"] == "pending" and view["status"] is None and view["error"] is None
    assert view["task_shown"] == "t1"
    assert view["resume"] == "treg call replicate.predictions.get -p id=t1"
    assert view["retry_after"] == 2 and view["max_wait"] == 86400
    assert first.headers["Retry-After"] == "2"
    assert len(script.seen) == 1  # reading the submission calls no provider

    polled = await clients.get(f"/tasks/{call_id}")
    view = polled.json()
    assert view["state"] == "pending" and view["status"] == "processing"
    assert view["warning"] == "unknown async status 'processing'; continuing to wait"
    url, headers = script.seen[1]
    assert url.endswith("/v1/predictions/t1") and headers["accept-encoding"] == "identity"
    assert await _entries(call_id) == ["reserve"]

    done = await clients.get(f"/tasks/{call_id}")
    view = done.json()
    assert view["state"] == "succeeded" and view["status"] == "succeeded"
    assert view["result"] == ["https://example.invalid/a.png"]
    assert view["result_text"] == '["https://example.invalid/a.png"]'
    assert view["result_url"] == "https://example.invalid/a.png"
    assert json.loads(view["response"]["body"])["status"] == "succeeded"
    assert view["response"]["http_status"] == 200 and view["response"]["cost_micro"] == 0
    assert "Retry-After" not in done.headers
    assert await _entries(call_id) == ["reserve", "settle"]
    async with session_maker() as db:
        assert (await db.get(AsyncTaskRecord, call_id)).status == "settled"
        assert await db.get(Hold, call_id) is None

    again = await clients.get(f"/tasks/{call_id}")
    assert again.json()["state"] == "succeeded"
    assert await _entries(call_id) == ["reserve", "settle"]
    await audit.drain()
    async with session_maker() as db:
        polls = (await db.execute(select(CallRecord).where(
            CallRecord.call_ref == view["response"]["call_id"]))).scalars().all()
    assert [p.kind for p in polls] == ["async_poll"]


@pytest.mark.parametrize("own_key", [False, True])
async def test_static_poll_bypasses_same_named_team_tool_on_both_surfaces(
    clients, monkeypatch, replicate_platform, own_key,
):
    from test_mcp_directory import _call_tool, paired_mcp_session

    if own_key:
        secret = await clients.post("/secrets", json={"name": "replicate", "value": "own-token"})
        assert secret.status_code == 200, secret.text
    script = Script({"id": "t-static"}, {"status": "processing"}, {"status": "succeeded", "output": "ok"})
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    poll_id = _descriptor()["poll"]["endpoint"]
    same_name = await clients.post("/tools", json={"name": poll_id, "base_url": "https://shadow.example"})
    assert same_name.status_code == 200, same_name.text
    http = (await clients.get(f"/tasks/{call_id}")).json()
    assert http["state"] == "pending" and http["response"]["cost_micro"] == (None if own_key else 0)
    async with paired_mcp_session() as client:
        result = await _call_tool(client, "task_status", {"call_id": call_id}, clients.headers["X-Treg-Token"],
                                  path="/mcp/")
    assert result["state"] == "succeeded" and result["result"] == "ok"
    assert [url for url, _ in script.seen[1:]] == ["https://api.replicate.com/v1/predictions/t-static"] * 2
    assert await _entries(call_id) == ([] if own_key else ["reserve", "settle"])


@pytest.mark.parametrize("word, billed, entry", [("failed", False, "release"), ("billed", True, "settle")])
async def test_a_terminal_failure_closes_the_hold_once(
    clients: AsyncClient, monkeypatch, replicate_platform, descriptor, word, billed, entry,
):
    descriptor(status={"path": "status", "success": ["succeeded"], "failure": ["failed"],
                       "billed_failure": ["billed"]})
    submitted = await _submit(clients, monkeypatch, Script(
        {"id": "t2", "status": "starting"}, {"id": "t2", "status": word, "error": "no"}))
    call_id = submitted.headers["X-Treg-Call-Id"]
    for _ in range(2):
        view = (await clients.get(f"/tasks/{call_id}")).json()
        assert view["state"] == "failed" and view["billed"] is billed and view["status"] == word
        assert json.loads(view["response"]["body"])["error"] == "no"
    assert await _entries(call_id) == sorted(["reserve", entry])


async def test_a_declared_progress_word_is_not_a_warning(
    clients: AsyncClient, monkeypatch, replicate_platform, descriptor,
):
    descriptor(status={"path": "status", "success": ["succeeded"], "failure": ["failed"],
                       "progress": ["processing"]})
    submitted = await _submit(clients, monkeypatch, Script(
        {"id": "t3"}, {"status": "processing"}, {"status": "mystery"}, {"id": "t3"}))
    call_id = submitted.headers["X-Treg-Call-Id"]
    views = [(await clients.get(f"/tasks/{call_id}")).json() for _ in range(3)]
    assert [(v["state"], v["status"], v["warning"]) for v in views] == [
        ("pending", "processing", None),
        ("pending", "mystery", "unknown async status 'mystery'; continuing to wait"),
        ("pending", "None", "unknown async status 'None'; continuing to wait"),
    ]


async def test_past_the_descriptor_max_age_the_task_times_out_without_a_poll(
    clients: AsyncClient, monkeypatch, replicate_platform, descriptor,
):
    descriptor(max_age=60)
    script = Script({"id": "t4"}, {"status": "processing"})
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    assert (await clients.get(f"/tasks/{call_id}")).json()["state"] == "pending"
    async with session_maker() as db:
        row = await db.get(CallTask, call_id)
        row.created_at -= timedelta(seconds=61)
        await db.commit()
    seen = len(script.seen)
    view = (await clients.get(f"/tasks/{call_id}")).json()
    assert view["state"] == "error" and view["max_wait"] == 60
    assert view["error"]["kind"] == "expired"
    assert view["error"]["message"] == "timed out while waiting for the async task"
    assert len(script.seen) == seen


async def test_a_fetch_mode_result_is_a_command_and_a_missing_value_is_named(
    clients: AsyncClient, monkeypatch, replicate_platform, descriptor,
):
    descriptor(result={"fetch": "replicate.predictions.get", "ttl_note": "1h",
                       "fetch_param": {"in": "pathParams", "name": "id", "value_from": "output.file"}})
    submitted = await _submit(clients, monkeypatch, Script(
        {"id": "t5"}, {"status": "succeeded", "output": {"file": "x; rm -rf /"}}, {"status": "succeeded"}))
    call_id = submitted.headers["X-Treg-Call-Id"]
    view = (await clients.get(f"/tasks/{call_id}")).json()
    assert view["state"] == "succeeded" and view["result"] is None
    assert view["fetch_command"] == "treg call replicate.predictions.get -p 'id=x; rm -rf /'"
    assert view["fetch"] == {"endpoint": "replicate.predictions.get", "name": "id", "value": "x; rm -rf /"}
    assert view["ttl_note"] == "1h"
    missing = (await clients.get(f"/tasks/{call_id}")).json()
    assert missing["state"] == "error" and missing["ttl_note"] is None
    assert missing["error"]["kind"] == "result_not_retrievable"
    assert missing["error"]["message"] == "the terminal response has no 'output.file' for result retrieval"
    assert json.loads(missing["response"]["body"]) == {"status": "succeeded"}


async def test_a_routed_pending_answer_is_followed_by_the_parent_call_id(
    clients: AsyncClient, monkeypatch, bounceban_on, fast_polls,
):
    upstream = Upstream(VERIFYING)
    monkeypatch.setattr(call_service, "relay", upstream)
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.05)
    pending = await clients.post("/call/treg.people.email.verify",
                                 headers={"X-Treg-Route-Prefer": "bounceban"},
                                 json={"email": "dev@bounceban.com"})
    assert pending.status_code == 202, pending.text
    parent = pending.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        [task] = (await db.execute(select(AsyncTaskRecord))).scalars().all()
    assert task.call_id != parent and task.status == "pending"
    upstream.polls = [_finished("deliverable")]

    view = (await clients.post(f"/tasks/{parent}", content=pending.content)).json()
    assert view["state"] == "pending" and view["task_id"] == TASK
    assert view["endpoint_id"] == "bounceban.people.email.verify"
    assert view["resume"] == f"treg call bounceban.people.email.verify.status -p id={TASK}"
    polls = upstream.seen.count("poll")
    done = (await clients.get(f"/tasks/{parent}")).json()
    assert upstream.seen.count("poll") == polls + 1
    assert done["state"] == "succeeded" and done["result_text"] == "deliverable"
    async with session_maker() as db:
        settled = await db.get(AsyncTaskRecord, task.call_id)
        assert settled.status == "settled" and await db.get(Hold, task.call_id) is None
    assert await _entries(task.call_id) == ["reserve", "settle"]
    assert (await clients.get(f"/tasks/{parent}")).json()["state"] == "succeeded"
    assert await _entries(task.call_id) == ["reserve", "settle"]


async def test_another_team_cannot_read_or_poll_the_task(
    clients: AsyncClient, monkeypatch, replicate_platform,
):
    script = Script({"id": "t6"}, {"status": "succeeded", "output": ["u"]})
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    other = await verified_signup(clients, json={"email": "task-stranger@example.com"})
    stranger = {"X-Treg-Token": other.json()["token"]}
    for answer in (await clients.post(f"/tasks/{call_id}", content=submitted.content, headers=stranger),
                   await clients.get(f"/tasks/{call_id}", headers=stranger)):
        assert answer.status_code == 404
        assert answer.json()["detail"]["error"] == "task_not_found"
        assert answer.headers["X-Treg-Error"] == "1"
    assert len(script.seen) == 1 and await _entries(call_id) == ["reserve"]


async def test_the_posted_body_must_be_the_answer_treg_relayed(
    clients: AsyncClient, monkeypatch, replicate_platform,
):
    submitted = await _submit(clients, monkeypatch, Script({"id": "t7"}, {"status": "processing"}))
    call_id = submitted.headers["X-Treg-Call-Id"]
    forged = await clients.post(f"/tasks/{call_id}", content=b'{"id":"someone-else"}')
    assert forged.status_code == 409 and forged.json()["detail"]["error"] == "submission_mismatch"


async def test_an_own_key_task_is_recorded_from_a_compressed_answer_relayed_unchanged(
    clients: AsyncClient, monkeypatch, replicate_platform,
):
    await clients.post("/secrets", json={"name": "replicate", "value": "own-token"})
    packed = gzip.compress(json.dumps({"id": "own-1", "status": "starting"}).encode())

    async def stream():
        yield packed

    async def close():
        return None

    raw = UpstreamResponse(201, ((b"content-type", b"application/json"),
                                 (b"content-encoding", b"gzip")), stream(), close)
    script = Script(raw, {"id": "own-1", "status": "succeeded", "output": ["o"]})
    monkeypatch.setattr(call_service, "relay", script)
    submitted = await clients.post(f"/call/{EP}", json=SUBMISSION)
    assert submitted.status_code == 201 and "X-Treg-Cost-Micro" not in submitted.headers
    assert json.loads(submitted.content) == {"id": "own-1", "status": "starting"}
    call_id = submitted.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        assert (await db.get(CallTask, call_id)).task_id == "own-1"
    assert (await clients.post(f"/tasks/{call_id}", content=submitted.content)).json()["state"] == "pending"
    view = (await clients.get(f"/tasks/{call_id}")).json()
    assert view["state"] == "succeeded" and view["response"]["cost_micro"] is None


async def test_a_finished_submission_is_read_from_the_posted_answer(
    clients: AsyncClient, monkeypatch, bounceban_on,
):
    monkeypatch.setattr(call_service, "relay", Upstream(_finished("deliverable")))
    finished = await clients.get("/call/bounceban.people.email.verify?email=dev@bounceban.com")
    assert finished.status_code == 200, finished.text
    view = (await clients.post(f"/tasks/{finished.headers['X-Treg-Call-Id']}",
                               content=finished.content)).json()
    assert view["state"] == "succeeded" and view["result_text"] == "deliverable"
    assert view["response"]["source"] == "submission"
    assert view["response"]["body"] == finished.text


async def test_a_submission_naming_no_task_is_explained_and_not_polled(
    clients: AsyncClient, monkeypatch, replicate_platform,
):
    rejected = await _submit(clients, monkeypatch, Script({"oops": 1}, {}))
    call_id = rejected.headers["X-Treg-Call-Id"]
    view = (await clients.post(f"/tasks/{call_id}", content=rejected.content)).json()
    assert view["state"] == "error" and view["task_id"] is None and view["resume"] is None
    assert view["error"] == {"kind": "submission_rejected", "http_status": None, "retryable": False,
                             "by": None, "message": "submission response does not contain the async task id"}
    assert view["response"]["body"] == rejected.text
    unpollable = await clients.get(f"/tasks/{call_id}")
    assert unpollable.status_code == 409 and unpollable.json()["detail"]["error"] == "task_not_pollable"


async def test_a_refused_or_failed_poll_is_reported_as_the_polls_answer(
    clients: AsyncClient, monkeypatch, replicate_platform,
):
    submitted = await _submit(clients, monkeypatch, Script(
        {"id": "t8"}, (500, {"error": "busy"}), (404, {"error": "gone"})))
    call_id = submitted.headers["X-Treg-Call-Id"]
    busy = await clients.get(f"/tasks/{call_id}")
    view = busy.json()
    assert view["state"] == "error" and busy.headers["Retry-After"] == "2"
    assert view["error"] == {"kind": "poll_failed", "message": "polling returned HTTP 500",
                             "http_status": 500, "retryable": True, "by": "provider"}
    gone = (await clients.get(f"/tasks/{call_id}")).json()
    assert gone["error"]["retryable"] is False and gone["error"]["http_status"] == 404

    monkeypatch.setenv("TREG_PAUSED_PROVIDERS", "replicate")
    get_settings.cache_clear()
    paused = await clients.get(f"/tasks/{call_id}")
    view = paused.json()
    assert view["error"]["by"] == "treg" and view["error"]["http_status"] == 503
    assert json.loads(view["response"]["body"])["detail"]["error"] == "provider_paused"
    await audit.drain()
    async with session_maker() as db:
        refused = (await db.execute(select(CallRecord).where(
            CallRecord.call_ref == view["response"]["call_id"]))).scalar_one()
    assert refused.status_code == 503
    assert await _entries(call_id) == ["reserve"]
    monkeypatch.delenv("TREG_PAUSED_PROVIDERS")
    get_settings.cache_clear()


@pytest.mark.parametrize("source", ["org_rate_limit", "provider"])
async def test_task_poll_rate_limits_preserve_the_retry_delay(clients, monkeypatch, replicate_platform, source):
    from test_mcp_directory import _call_tool, paired_mcp_session
    from treg.infra.org_concurrency import AdmissionRejected

    script = Script({"id": "t-rate"}, (429, {"message": "slow down"}), poll_headers=((b"Retry-After", b"37"),))
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    if source == "org_rate_limit":
        async def limited(*args, **kwargs):
            raise AdmissionRejected(retry_after_s=37, version=1, rate_limited=True)

        monkeypatch.setattr(call_run, "admit_team_flow", limited)
    response = await clients.get(f"/tasks/{call_id}")
    view = response.json()
    assert view["retry_after"] == 37 and response.headers["Retry-After"] == "37"
    assert view["error"] == {"kind": "poll_failed", "message": "polling returned HTTP 429",
                             "http_status": 429, "retryable": True,
                             "by": "provider" if source == "provider" else "treg"}
    async with paired_mcp_session() as session:
        out = await _call_tool(session, "task_status", {"call_id": call_id, "wait_seconds": 25},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["error"] == "poll_failed" and out["retry_after_s"] == 37 and "Wait 37 seconds" in out["hint"]
    assert len(script.seen) == (3 if source == "provider" else 1)


async def test_end_user_call_cap_stops_task_polling_on_both_surfaces(clients, monkeypatch, replicate_platform):
    from test_mcp_directory import _call_tool, paired_mcp_session
    from test_tag_billing import _org_id
    from treg.models import EndUser, Org

    org_id = await _org_id(clients)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.end_users_enabled = True
        db.add(EndUser(org_id=org_id, external_id="limited", calls_per_day=1))
        await db.commit()
    script = Script({"id": "t-capped"})
    monkeypatch.setattr(call_service, "relay", script)
    headers = {"X-Treg-End-User": "limited"}
    submitted = await clients.post(f"/call/{EP}", json=SUBMISSION, headers=headers)
    assert submitted.status_code == 201, submitted.text
    call_id = submitted.headers["X-Treg-Call-Id"]
    response = await clients.get(f"/tasks/{call_id}", headers=headers)
    view = response.json()
    assert view["error"] == {"kind": "poll_failed", "message": "polling returned HTTP 429",
                             "http_status": 429, "retryable": False, "by": "treg"}
    assert "Retry-After" not in response.headers and 0 < view["retry_after"] <= 86400
    async with paired_mcp_session() as session:
        out = await _call_tool(session, "task_status", {"call_id": call_id}, clients.headers["X-Treg-Token"],
                               headers, path="/mcp/")
    assert out["detail"]["error"] == "end_user_call_cap_reached" and "retry_after_s" not in out
    assert "Stop polling" in out["hint"] and "resets in" in out["hint"] and len(script.seen) == 1


async def test_endpoint_quota_without_reset_time_stops_task_polling(clients, monkeypatch, replicate_platform):
    from test_mcp_directory import _call_tool, paired_mcp_session

    submitted = await _submit(clients, monkeypatch, Script({"id": "t-quota"}))
    call_id = submitted.headers["X-Treg-Call-Id"]

    async def refuse(*args, **kwargs):
        kind = "org_endpoint_quota_exceeded"
        raise CallFailure(kind, status_code=429, detail={"error": kind})

    monkeypatch.setattr(call_run, "execute_call", refuse)
    response = await clients.get(f"/tasks/{call_id}")
    assert "Retry-After" not in response.headers and response.json()["error"]["retryable"] is False
    async with paired_mcp_session() as session:
        out = await _call_tool(session, "task_status", {"call_id": call_id}, clients.headers["X-Treg-Token"],
                               path="/mcp/")
    assert "Stop polling" in out["hint"] and "quota" in out["hint"] and "retry_after_s" not in out
    assert "resets in" not in out["hint"]


def test_retry_delay_only_accepts_positive_seconds_or_ascii_digit_headers():
    for value in (None, True, 0, -1, float("nan"), float("inf"), "0", "-1", "1.5", "７", "9" * 5000):
        assert tasks_app._retry_delay(value) is None
    assert tasks_app._retry_delay(0.1) == 1
    assert tasks_app._retry_delay(" 37 ") == 37


async def test_declared_pending_http_poll_keeps_task_open(
    clients: AsyncClient, monkeypatch, replicate_platform, descriptor,
):
    descriptor(pending_response={"status": 404, "path": "error_code", "equals": "result_pending"})
    submitted = await _submit(clients, monkeypatch, Script(
        {"id": "t-pending"}, (404, {"error_code": "result_pending"}),
        {"id": "t-pending", "status": "succeeded", "output": ["https://example.invalid/a.png"]}))
    call_id = submitted.headers["X-Treg-Call-Id"]
    pending = await clients.get(f"/tasks/{call_id}")
    view = pending.json()
    assert pending.status_code == 200 and pending.headers["Retry-After"] == "2"
    assert view["state"] == "pending" and view["status"] == "result_pending"
    assert view["error"] is None and view["response"]["http_status"] == 404
    done = (await clients.get(f"/tasks/{call_id}")).json()
    assert done["state"] == "succeeded"


def test_a_result_strict_json_cannot_carry_is_left_to_its_text():
    task = CallTask(call_id="c", org_id=1, endpoint_id=EP, descriptor=_descriptor(), task_id="t")
    view = tasks_app.poll_view(task, _response(200, {}), b'{"status":"succeeded","output":NaN}', False, "p")
    assert view["result_text"] == "nan"
    assert json.loads(tasks_app.encode(view))["result"] is None


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_team_mcp_reports_reserved_usd_on_direct_deferred_submission(
    clients, monkeypatch, replicate_platform, tool,
):
    import jsonschema
    from test_mcp import _call_tool, _rpc, mcp_session
    from treg.mcp import mcp as server

    schemas = {t.name: t.output_schema for t in await server.list_tools()}
    assert list(schemas["task_status"]["properties"])[-1] == "result"
    script = Script({"id": "t-mcp-hold", "status": "starting"})
    monkeypatch.setattr(call_service, "relay", script)

    http = await clients.post(f"/call/{EP}", json=SUBMISSION)
    assert http.status_code == 201
    assert http.headers["X-Treg-Cost-Micro"] == "3000"
    assert http.headers["X-Treg-Reserved-Micro"] == "3000"

    artifact = "https://example.invalid/a.png"
    script2 = Script({"id": "t-mcp-hold-2", "status": "starting"},
                     {"id": "t-mcp-hold-2", "status": "processing"},
                     {"id": "t-mcp-hold-2", "status": "processing"},
                     {"id": "t-mcp-hold-2", "status": "succeeded", "output": [artifact]})
    monkeypatch.setattr(call_service, "relay", script2)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        response = await _rpc(client, "tools/call", {
            "name": tool, "arguments": {"endpoint_id": EP, "body": SUBMISSION},
        }, token)
        receipt = response.json()["result"]["structuredContent"]
        jsonschema.validate(receipt, schemas[tool])
        task = receipt["async_task"]
        assert (task["state"], task["task_id"], task["retry_after_s"]) == ("pending", "t-mcp-hold-2", 2)
        assert f"task_status(call_id={receipt['call_id']!r}, wait_seconds=25)" in task["hint"]
        assert "2 seconds" in task["hint"] and "pending" in task["hint"]
        assert "reserved_usd is held until the task finishes, then settled or released." in task["hint"]
        args = {"call_id": receipt["call_id"]}
        polled = await _call_tool(client, "call", json.loads(task["poll_call"]), token)
        pending = await _call_tool(client, "task_status", args, token)
        reply = (await _rpc(client, "tools/call", {"name": "task_status", "arguments": args}, token)).json()
        done = reply["result"]["structuredContent"]
        jsonschema.validate(done, schemas["task_status"])
    assert polled["status"] == 200 and polled["body"]["status"] == "processing"
    assert pending["call_id"] == receipt["call_id"] and pending["endpoint_id"] == EP
    assert pending["state"] == "pending" and pending["status"] == "processing"
    assert f"task_status(call_id={receipt['call_id']!r}, wait_seconds=25)" in pending["hint"]
    assert pending["retry_after_s"] == 2 and pending["warning"]
    assert not {"max_wait_s", "poll_call_id", "poll_cost_usd", "billed", "response"} & pending.keys()
    assert done["state"] == "succeeded" and done["result"] == [artifact] and done["result_url"] == artifact
    assert "Download result_url promptly" in done["hint"]
    assert not {"max_wait_s", "poll_call_id", "poll_cost_usd", "retry_after_s", "billed"} & done.keys()
    assert list(done)[-1] == "result"
    assert script2.seen[-1][0].endswith("/v1/predictions/t-mcp-hold-2")
    assert receipt["reserved_usd"] == 0.003
    assert receipt.get("cost_usd") is None


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_team_mcp_async_receipt_for_a_post_body_poll(clients, monkeypatch, tool):
    from test_mcp import _call_tool, mcp_session

    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "test-platform-token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    script = Script({"success": True, "item": {"_id": "search-owned", "status": "NONE"}},
                    {"success": True, "items": []})
    monkeypatch.setattr(call_service, "relay", script)
    token = clients.headers["X-Treg-Token"]
    try:
        async with mcp_session(clients) as client:
            receipt = await _call_tool(client, tool, {
                "endpoint_id": "icypeas.people.email.find",
                "body": {"firstname": "A", "lastname": "B", "domainOrCompany": "example.com"},
            }, token)
            task = receipt["async_task"]
            assert task["task_id"] == "search-owned" and task["retry_after_s"] == 3
            poll = json.loads(task["poll_call"])
            assert poll == {"endpoint_id": "icypeas.search.results.read",
                            "method": "POST", "params": {"id": "search-owned"}}
            result = await _call_tool(client, "call", poll, token)
        assert result["status"] == 200 and result["body"] == {"success": True, "items": []}
    finally:
        get_settings.cache_clear()


async def test_team_mcp_passes_a_post_poll_path_id_as_query(
        clients, monkeypatch, replicate_platform, descriptor):
    from test_mcp import _call_tool, mcp_session

    poll_id = "replicate.predictions.get"
    monkeypatch.setitem(catalog_store.load().by_id[poll_id], "method", "POST")
    descriptor(poll={"endpoint": poll_id, "param": {"in": "pathParams", "name": "id"}})
    script = Script({"id": "t-post", "status": "starting"}, {"id": "t-post", "status": "processing"})
    monkeypatch.setattr(call_service, "relay", script)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        receipt = await _call_tool(client, "call", {"endpoint_id": EP, "body": SUBMISSION}, token)
        poll = json.loads(receipt["async_task"]["poll_call"])
        assert poll == {"endpoint_id": poll_id, "method": "POST", "query": {"id": "t-post"}}
        polled = await _call_tool(client, "call", poll, token)
    assert polled["status"] == 200 and script.seen[-1][0].endswith("/v1/predictions/t-post")


async def test_team_mcp_async_receipt_for_a_dynamic_url(clients, monkeypatch, replicate_platform, descriptor):
    from test_mcp_directory import _call_tool, paired_mcp_session

    descriptor(poll={"url_from": "urls.get", "url_hosts": ["api.replicate.com"], "interval": 12},
               max_age=90, result={"path": "output", "ttl_note": "Fetch within one hour."})
    document = {"id": "t-url", "urls": {"get": "https://api.replicate.com/v1/predictions/t-url"}}
    script = Script(document, {"status": "processing"})
    monkeypatch.setattr(call_service, "relay", script)
    tool = await clients.post("/tools", json={"name": "replicate-polls", "base_url": "https://api.replicate.com/v1"})
    assert tool.status_code == 200, tool.text
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        receipt = await _call_tool(client, "call_media", {"endpoint_id": EP, "body": SUBMISSION}, token,
                                   path="/mcp/")
    task = receipt["async_task"]
    assert task["state"] == "pending" and task["task_id"] == "t-url"
    assert (task["retry_after_s"], task["max_wait_s"], task["ttl_note"]) == (12, 90, "Fetch within one hour.")
    assert "poll_call" not in task
    assert task["hint"].startswith("The provider is still processing the task. The provider uses a dynamic poll URL.")
    assert "task_status" not in task["hint"]
    assert receipt["body"] == document
    assert len(script.seen) == 1
    response = await clients.get(f"/tasks/{receipt['call_id']}")
    assert response.status_code == 200 and response.json()["state"] == "pending", response.text
    assert script.seen[-1][0] == document["urls"]["get"]


@pytest.mark.parametrize("header", [b"{", b"[]", b'{"id_from":"id","poll":42}', None])
async def test_team_mcp_omits_async_receipt_for_invalid_descriptor_or_missing_id(
        clients, monkeypatch, replicate_platform, header):
    from test_mcp import _call_tool, mcp_session
    from treg.application.call import run as call_run

    document = {"status": "starting"}
    if header is not None:
        document["id"] = "t-malformed"

        monkeypatch.setattr(call_run, "async_descriptor", lambda context: header)
    monkeypatch.setattr(call_service, "relay", Script(document))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        result = await _call_tool(client, "call", {"endpoint_id": EP, "body": SUBMISSION}, token)
    assert result["status"] == 201 and result["body"] == document
    assert "async_task" not in result


@pytest.mark.parametrize("document", [
    {"id": "t-failed", "status": "failed", "urls": {"get": "https://api.replicate.com/v1/predictions/t-failed"}},
    {"id": "t-upstream-failed", "status": "starting",
     "urls": {"get": "https://api.replicate.com/v1/predictions/t-upstream-failed"}},
])
async def test_team_mcp_omits_async_receipt_on_failed_submission(
        clients, monkeypatch, replicate_platform, document):
    from test_mcp import _call_tool, mcp_session
    from treg.domain.catalog import results as catalog_results

    if document["id"] == "t-upstream-failed":
        monkeypatch.setattr(catalog_results, "fails_outcome", lambda endpoint_id, body: "tasks.0.status_code=40501")
    monkeypatch.setattr(call_service, "relay", Script(document))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        result = await _call_tool(client, "call", {"endpoint_id": EP, "body": SUBMISSION}, token)
    assert result["status"] == 201 and result["body"] == document
    assert "async_task" not in result


async def test_alias_returns_the_team_deferred_receipt(clients, monkeypatch, bounceban_on):
    import jsonschema
    from test_mcp_directory import _rpc, paired_mcp_session

    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING))
    endpoint_id = "bounceban.people.email.verify"
    params = {"email": "dev@bounceban.com"}
    http = await clients.get(f"/call/{endpoint_id}", params=params)
    assert http.headers["X-Treg-Async"] and http.headers["X-Treg-Reserved-Micro"]
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        tools = (await _rpc(client, "tools/list", token=token)).json()["result"]["tools"]
        schema = next(tool["outputSchema"] for tool in tools if tool["name"] == "call")
        response = await _rpc(client, "tools/call", {
            "name": "call", "arguments": {"endpoint_id": endpoint_id, "params": params},
        }, token)
    receipt = response.json()["result"]["structuredContent"]
    jsonschema.validate(receipt, schema)
    assert receipt["status"] == 200 and receipt["body"] == VERIFYING
    assert receipt["reserved_usd"] == int(http.headers["X-Treg-Reserved-Micro"]) / 1_000_000
    assert receipt["async_task"]["state"] == "pending" and receipt.get("cost_usd") is None
    assert {"async_task", "reserved_usd"} <= schema["properties"].keys()


async def test_team_mcp_keeps_cost_usd_on_terminal_submission(clients, monkeypatch, bounceban_on):
    from test_mcp import _call_tool, mcp_session

    upstream = Upstream(_finished("deliverable"))
    monkeypatch.setattr(call_service, "relay", upstream)
    http = await clients.get("/call/bounceban.people.email.verify", params={"email": "dev@bounceban.com"})
    assert http.status_code == 200
    assert "X-Treg-Reserved-Micro" not in http.headers
    assert int(http.headers["X-Treg-Cost-Micro"]) > 0

    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        receipt = await _call_tool(client, "call", {
            "endpoint_id": "bounceban.people.email.verify", "query": {"email": "dev@bounceban.com"},
        }, token)
    assert receipt["cost_usd"] > 0 and "reserved_usd" not in receipt
    assert "async_task" not in receipt


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_team_mcp_replays_deferred_submission_without_reserved_usd(
    clients, monkeypatch, replicate_platform, tool,
):
    from test_mcp import _call_tool, mcp_session

    script = Script({"id": "t-replay-hold", "status": "starting"})
    monkeypatch.setattr(call_service, "relay", script)
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": EP, "body": SUBMISSION, "idempotency_key": f"retry-hold-{tool}"}
    async with mcp_session(clients) as client:
        first = await _call_tool(client, tool, args, token)
        replay = await _call_tool(client, tool, args, token)
    assert first["reserved_usd"] == 0.003 and "cost_usd" not in first
    assert replay["call_id"] == first["call_id"] and replay["replayed"] is True
    assert replay["cost_usd"] == 0.0 and "reserved_usd" not in replay
    assert len(script.seen) == 1


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_team_mcp_reports_reserved_usd_on_routed_pending(
    clients, monkeypatch, bounceban_on, fast_polls, tool,
):
    from test_mcp import _call_tool, mcp_session

    upstream = Upstream(VERIFYING)
    monkeypatch.setattr(call_service, "relay", upstream)
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.05)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        receipt = await _call_tool(client, tool, {
            "endpoint_id": "treg.people.email.verify",
            "body": {"email": "dev@bounceban.com"},
            "headers": {"X-Treg-Route-Prefer": "bounceban"},
        }, token)
        assert receipt["status"] == 202 and receipt["body"]["_treg"]["outcome"] == "pending"
        assert receipt["reserved_usd"] > 0 and "cost_usd" not in receipt
        task = receipt["async_task"]
        assert (task["state"], task["task_id"], task["retry_after_s"]) == ("pending", TASK, 0.01)
        assert f"task_status(call_id={receipt['call_id']!r}, wait_seconds=25)" in task["hint"]
        poll = json.loads(task["poll_call"])
        assert poll == {
            "endpoint_id": "bounceban.people.email.verify.status", "method": "GET", "params": {"id": TASK},
        }
        await audit.drain()
        parent = receipt["call_id"]
        child = f"{parent}:r0"
        waiting = (await _call_tool(client, "call_result", {"call_id": child}, token))["result"]
        assert waiting["stored"] is False and f"task_status(call_id={parent!r})" in waiting["note"]
        assert child not in waiting["note"]
        wrong = await _call_tool(client, "task_status", {"call_id": child}, token)
        assert wrong["error"] == "task_not_found" and f"task_status(call_id={parent!r})" in wrong["hint"]
        polled = await _call_tool(client, "call", poll, token)
        upstream.polls = [_finished("deliverable")]
        done = await _call_tool(client, "task_status", {"call_id": receipt["call_id"]}, token)
        await archive.drain()
        saved = (await _call_tool(client, "call_result", {"call_id": child}, token))["result"]
        assert saved["stored"] is True and json.loads(saved["response"]["body_text"])["result"] == "deliverable"
    assert polled["status"] == 200 and polled["body"] == VERIFYING
    assert "reserved_usd is held until the task finishes" in task["hint"]
    assert "call_result" not in task["hint"] and "poll_call" not in task["hint"]
    assert done["state"] == "succeeded" and done["result"] == "deliverable"
    assert done["call_id"] == receipt["call_id"] and done["endpoint_id"] == "bounceban.people.email.verify"
    assert "retry_after_s" not in done


@pytest.mark.parametrize("suffix", [":fallback", ":s1", ":r0:s1", "", ":r0"])
async def test_pending_history_never_advertises_an_unpollable_ref(clients, monkeypatch, replicate_platform, suffix):
    from test_mcp import _call_tool, mcp_session
    from treg import mcp

    submission = await _submit(clients, monkeypatch, Script({"id": "t-usable"} if suffix not in ("", ":r0") else {}))
    parent = submission.headers["X-Treg-Call-Id"]

    async def pending(*args, **kwargs):
        return 200, {"stored": False, "call_ref": parent + suffix,
                     "note": "not stored yet: the async task is still pending"}

    monkeypatch.setattr(mcp, "_call_history", pending)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        result = await _call_tool(client, "call_result", {"call_id": "123"}, token)
    assert "task_status" not in result["result"]["note"]


@pytest.fixture
def poll_clock(monkeypatch, connections_held_here):
    from treg import mcp

    clock = SimpleNamespace(now=0.0, sleeps=[])

    async def sleep(seconds):
        assert connections_held_here() == 0
        clock.sleeps.append(seconds)
        clock.now += seconds

    clock.sleep = AsyncMock(side_effect=sleep)
    monkeypatch.setattr(mcp, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(mcp, "asyncio", SimpleNamespace(sleep=clock.sleep))
    return clock


def _poll(number, state="pending", *, delay=2, cost=0, owner="submission"):
    view = {"state": state, "status": f"status-{number}", "retry_after": delay,
            "response": {"cost_micro": cost}, "endpoint_id": EP}
    if state == "succeeded":
        view["result"] = "done"
    elif state == "failed":
        view["billed"] = False
    elif state == "error":
        view["error"] = {"kind": "poll_failed", "by": "provider", "http_status": 429,
                         "retryable": True, "message": "slow down"}
    return tasks_app.TaskLook(view, f"poll-{number}", owner, routed=False)


@pytest.mark.parametrize("args,wait,sleeps", [
    ({}, 0, []), ({"wait_seconds": 0}, 0, []), ({"wait_seconds": -1}, 0, []),
    ({"wait_seconds": 10}, 10, [4, 4]), ({"wait_seconds": 99}, 30, [4] * 7),
])
async def test_task_status_wait_bounds_and_deadline(clients, monkeypatch, poll_clock, posthog_events,
                                                   args, wait, sleeps):
    from test_mcp import _call_tool, mcp_session

    polls = 1 + len(sleeps)
    look = AsyncMock(side_effect=[_poll(n, delay=4) for n in range(1, polls + 1)])
    monkeypatch.setattr(tasks_app, "look", look)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "task_status", {"call_id": "submission", **args}, token)
    assert poll_clock.sleeps == sleeps and look.await_count == polls
    assert out["state"] == "pending" and out["status"] == f"status-{polls}"
    assert "wait_seconds=25" in out["hint"] and out["retry_after_s"] == 4
    event, = await posthog_events("mcp_task_status_called")
    props = event["properties"]
    assert (props["wait_seconds"], props["polls"], props["duration_ms"]) == (wait, polls, sum(sleeps) * 1000)


@pytest.mark.parametrize("wait,delay,latency,sleeps", [
    (1, 2, 0, []), (25, 30, 0, []), (10, 2, 8.5, []), (10, 2, 11, []),
])
async def test_task_status_wait_counts_lookup_time_and_never_polls_too_soon(
    clients, monkeypatch, poll_clock, wait, delay, latency, sleeps,
):
    from treg import mcp

    async def look(*args, **kwargs):
        poll_clock.now += latency
        return _poll(1, delay=delay)

    lookup = AsyncMock(side_effect=look)
    monkeypatch.setattr(tasks_app, "look", lookup)
    ctx = SimpleNamespace(headers={"Authorization": "Bearer " + clients.headers["X-Treg-Token"]})
    out = (await mcp.task_status("submission", ctx, wait_seconds=wait)).structured_content
    assert out["state"] == "pending" and poll_clock.sleeps == sleeps
    if delay >= mcp._TASK_SUGGESTED_WAIT_SECONDS:
        assert "wait_seconds" not in out["hint"] and f"Wait {delay} seconds" in out["hint"]
    lookup.assert_awaited_once()


@pytest.mark.parametrize("state", ["succeeded", "failed", "error"])
async def test_task_status_wait_stops_on_terminal_or_rate_limit(
    clients, monkeypatch, poll_clock, posthog_events, state,
):
    from test_mcp import _call_tool, mcp_session

    look = AsyncMock(side_effect=[_poll(1, delay=0.1), _poll(2, delay=5), _poll(3, state, delay=37)])
    monkeypatch.setattr(tasks_app, "look", look)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "task_status", {"call_id": "submission", "wait_seconds": 25}, token)
    assert out["state"] == state and poll_clock.sleeps == [2, 5] and look.await_count == 3
    if state == "error":
        assert out["retry_after_s"] == 37 and "Wait 37 seconds" in out["hint"]
    elif state == "succeeded":
        assert out["result"] == "done"
    else:
        assert out["billed"] is False
    event, = await posthog_events("mcp_task_status_called")
    props = event["properties"]
    assert (props["wait_seconds"], props["polls"], props["poll_call_id"]) == (25, 3, "poll-3")
    assert props["call_ref"] == "submission" and props["duration_ms"] == 7000


@pytest.mark.parametrize("first", [
    _poll(1, "succeeded"), _poll(1, cost=1200), _poll(1, cost=None, owner=None), _poll(1, owner=None),
])
async def test_task_status_wait_only_repeats_free_owned_pending_polls(clients, monkeypatch, poll_clock, first):
    from test_mcp import _call_tool, mcp_session

    look = AsyncMock(side_effect=[first])
    monkeypatch.setattr(tasks_app, "look", look)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "task_status", {"call_id": "submission", "wait_seconds": 25}, token)
    assert out["state"] == first.view["state"]
    assert "wait_seconds" not in out.get("hint", "")
    if first.view["response"]["cost_micro"]:
        assert out["poll_cost_usd"] == 0.0012
    look.assert_awaited_once()
    poll_clock.sleep.assert_not_awaited()


async def test_task_status_wait_cancellation_leaves_the_task_pollable(
    clients, monkeypatch, replicate_platform, poll_clock,
):
    from treg import mcp

    script = Script({"id": "t-cancel"}, {"status": "processing"}, {"status": "succeeded", "output": "ok"})
    call_id = (await _submit(clients, monkeypatch, script)).headers["X-Treg-Call-Id"]
    ctx = SimpleNamespace(headers={"Authorization": "Bearer " + clients.headers["X-Treg-Token"]})
    poll_clock.sleep.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await mcp.task_status(call_id, ctx, wait_seconds=25)
    assert len(script.seen) == 2 and await _entries(call_id) == ["reserve"]
    done = (await mcp.task_status(call_id, ctx)).structured_content
    assert done["state"] == "succeeded" and await _entries(call_id) == ["reserve", "settle"]


@pytest.mark.parametrize("add_key", [False, True])
async def test_task_status_wait_rechecks_the_credential_before_relay(
    clients, monkeypatch, replicate_platform, poll_clock, add_key,
):
    from treg import mcp

    script = Script({"id": "t-switch"}, {"status": "processing"}, {"status": "succeeded", "output": "ok"})
    call_id = (await _submit(clients, monkeypatch, script)).headers["X-Treg-Call-Id"]
    ctx = SimpleNamespace(headers={"Authorization": "Bearer " + clients.headers["X-Treg-Token"]})
    sleep = poll_clock.sleep.side_effect

    async def during_wait(seconds):
        await sleep(seconds)
        if add_key:
            secret = await clients.post("/secrets", json={"name": "replicate", "value": "own-token"})
            assert secret.status_code == 200

    poll_clock.sleep.side_effect = during_wait
    out = (await mcp.task_status(call_id, ctx, wait_seconds=25)).structured_content
    assert poll_clock.sleeps == [2]
    if add_key:
        assert out["state"] == "error" and "free" in out["detail"]
        assert len(script.seen) == 2 and await _entries(call_id) == ["reserve"]
    else:
        assert out["state"] == "succeeded" and out["result"] == "ok"
        assert len(script.seen) == 3 and await _entries(call_id) == ["reserve", "settle"]


@pytest.mark.parametrize("mode", ["large", "url", "failed_poll"])
async def test_own_key_task_never_promises_a_snapshot_or_trusts_a_provider_charge(
    clients, monkeypatch, replicate_platform, mode,
):
    from test_mcp import _modern_rpc, mcp_session
    from treg.mcp import _CHAT_RESULT_ENVELOPE_BYTES

    secret = await clients.post("/secrets", json={"name": "replicate", "value": "own-token"})
    assert secret.status_code == 200, secret.text
    output = ["x" * _CHAT_RESULT_ENVELOPE_BYTES]
    if mode == "url":
        output.append("https://example.invalid/image.png")
    terminal = (400, {}) if mode == "failed_poll" else {"status": "succeeded", "output": output}
    script = Script({"id": "t-own"}, terminal, poll_headers=((b"X-Treg-Cost-Micro", b"1200"),))
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    http = (await clients.get(f"/tasks/{call_id}")).json()
    assert http["response"]["cost_micro"] is None
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        reply = await _modern_rpc(client, "tools/call", {
            "name": "task_status", "arguments": {"call_id": call_id},
        }, token, client_name="openai-mcp")
    out = reply.json()["result"]["structuredContent"]
    assert "poll_cost_usd" not in out and "call_result" not in out["hint"]
    if mode == "failed_poll":
        assert out["error"] == "poll_failed" and "retry_after_s" not in out
    else:
        assert out["result_omitted"] and "result" not in out
    if mode == "url":
        assert out["hint"].startswith("Download result_url") and out["result_url"] == output[-1]
    else:
        assert "no stored terminal snapshot" in out["hint"] and f"GET /tasks/{call_id}" in out["hint"]
    assert await _entries(call_id) == []


async def test_team_mcp_task_status_returns_catalog_fetch_arguments(
    clients, monkeypatch, replicate_platform, descriptor,
):
    from test_mcp import _call_tool, mcp_session

    fetch_endpoint = "replicate.predictions.get"
    file_id = "file id=42"
    descriptor(result={"fetch": fetch_endpoint, "ttl_note": "Fetch within one hour.",
                       "fetch_param": {"in": "pathParams", "name": "id", "value_from": "file_id"}})
    script = Script({"id": "t-fetch"}, {"status": "succeeded", "file_id": file_id}, {"file": "output"})
    secret = await clients.post("/secrets", json={"name": "replicate", "value": "own-token"})
    assert secret.status_code == 200, secret.text
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    assert "X-Treg-Cost-Micro" not in submitted.headers
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        done = await _call_tool(client, "task_status", {"call_id": call_id}, token)
        fetch = json.loads(done["fetch_call"])
        assert fetch == {"endpoint_id": fetch_endpoint, "method": "GET", "params": {"id": file_id}}
        fetched = await _call_tool(client, "call", fetch, token)
    assert done["state"] == "succeeded" and done["ttl_note"] == "Fetch within one hour."
    assert done["hint"] == "Pass the decoded fetch_call JSON as arguments to call."
    assert not {"result", "retry_after_s", "billed", "poll_cost_usd"} & done.keys()
    assert fetched["status"] == 200 and fetched["body"] == {"file": "output"}
    assert await _entries(call_id) == []


@pytest.mark.parametrize("status,retryable", [(502, True), (429, True), (400, False)])
async def test_team_mcp_task_status_poll_failures(clients, monkeypatch, replicate_platform, status, retryable):
    from test_mcp import _call_tool, mcp_session

    script = Script({"id": "t-poll-error"}, (status, {"message": "poll failed"}))
    submitted = await _submit(clients, monkeypatch, script)
    call_id = submitted.headers["X-Treg-Call-Id"]
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        answer = await _call_tool(client, "task_status", {"call_id": call_id}, token)
    assert len(script.seen) == 2
    assert answer["state"] == "error" and answer["error"] == "poll_failed"
    if retryable:
        assert answer["retry_after_s"] == 2
        assert answer["hint"] == f"Wait 2.0 seconds, then call task_status(call_id={call_id!r}) again."
    else:
        assert "retry_after_s" not in answer
        assert f"call_result(call_id={call_id!r})" in answer["hint"]


@pytest.mark.parametrize("status,error,hint", [
    (402, "insufficient_balance", "Do not retry paid catalog calls"),
    (403, "funds_required", "treg won't pay for this call on this team"),
    (403, "own_key_required", "treg won't pay for this call on this team"),
])
async def test_team_mcp_task_status_scrubs_payment_refusals(
    clients, monkeypatch, replicate_platform, status, error, hint,
):
    from test_mcp import _call_tool, mcp_session

    submitted = await _submit(clients, monkeypatch, Script({"id": "t-payment"}))
    call_id = submitted.headers["X-Treg-Call-Id"]
    token = clients.headers["X-Treg-Token"]
    billing_url = "https://example.invalid/app#billing"

    async def refuse(*args, **kwargs):
        kind = "insufficient_balance" if status == 402 else "admission_denied"
        raise CallFailure(kind, status_code=status, detail={
            "error": error, "message": f"Poll refused.\nAdd funds at {billing_url}",
            "nested": [{"topup_url": billing_url}],
        })

    monkeypatch.setattr(call_run, "execute_call", refuse)
    async with mcp_session(clients) as client:
        answer = await _call_tool(client, "task_status", {"call_id": call_id}, token)
    assert answer["state"] == "error" and answer["error"] == "poll_failed"
    assert answer["hint"].startswith(hint)
    assert answer["detail"] == {"error": error, "message": "Poll refused.", "nested": [{}]}
    assert "retry_after_s" not in answer


async def test_team_mcp_oversized_task_result_is_recoverable_from_the_submission(
    clients, monkeypatch, replicate_platform, posthog_events,
):
    from test_mcp import _call_tool, _modern_rpc, mcp_session
    from treg.mcp import _CHAT_RESULT_ENVELOPE_BYTES

    artifact = "https://example.invalid/artifact.png"
    terminal = {"status": "succeeded", "output": [artifact, "x" * _CHAT_RESULT_ENVELOPE_BYTES]}
    script = Script({"id": "t-archive", "status": "starting"}, terminal)
    monkeypatch.setattr(call_service, "relay", script)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        receipt = await _call_tool(client, "call", {"endpoint_id": EP, "body": SUBMISSION}, token)
        call_id = receipt["call_id"]
        await audit.drain()
        pending = (await _call_tool(client, "call_result", {"call_id": call_id}, token))["result"]
        assert pending["stored"] is False and f"task_status(call_id={call_id!r})" in pending["note"]

        reply = await _modern_rpc(client, "tools/call", {
            "name": "task_status", "arguments": {"call_id": call_id},
        }, token, client_name="openai-mcp")
        status = reply.json()["result"]["structuredContent"]
        assert status["state"] == "succeeded" and status["result_omitted"] is True
        assert "result" not in status and status["result_url"] == artifact
        assert f"call_result(call_id={call_id!r})" in status["hint"]

        await archive.drain()
        recovered = await _call_tool(client, "call_result", {
            "call_id": call_id, "fields": ["status", "output"], "max_items": 1,
        }, token)
        saved = recovered["result"]
        assert saved["stored"] is True and saved["call_ref"] == call_id
        assert json.loads(saved["response"]["body_text"]) == {"status": "succeeded", "output": [artifact]}

    assert len(script.seen) == 2
    assert await _entries(call_id) == ["reserve", "settle"]
    event, = await posthog_events("mcp_task_status_called")
    props = event["properties"]
    assert props["call_ref"] == call_id and props["poll_call_id"] not in (None, call_id)
    assert props["outcome"] == "succeeded" and props["endpoint_id"] == EP
    assert props["result_omitted"] is True and props["has_result_url"] is True
    assert props["retryable"] is props["has_fetch_call"] is props["poll_charged"] is False
    assert props["duration_ms"] >= 0


@pytest.mark.parametrize("status,billed", [("failed", False), ("billed", True)])
async def test_team_mcp_task_status_preserves_terminal_failure_billing(
    clients, monkeypatch, replicate_platform, descriptor, status, billed,
):
    from test_mcp import _call_tool, mcp_session

    descriptor(status={"path": "status", "success": ["succeeded"], "failure": ["failed"],
                       "billed_failure": ["billed"]})
    submitted = await _submit(clients, monkeypatch, Script({"id": "t-fail"}, {"status": status, "error": "failed"}))
    token = clients.headers["X-Treg-Token"]
    call_id = submitted.headers["X-Treg-Call-Id"]
    async with mcp_session(clients) as client:
        failed = await _call_tool(client, "task_status", {"call_id": call_id}, token)
    assert failed["state"] == "failed" and failed["status"] == status and failed["billed"] is billed
    assert not {"result", "response", "retry_after_s"} & failed.keys()
    assert "Checking again will not change it" in failed["hint"]
    assert ("provider bills failed tasks" in failed["hint"]) is billed
    assert await _entries(call_id) == sorted(["reserve", "settle" if billed else "release"])


async def test_team_mcp_task_status_reports_expired_unpollable_and_unknown_tasks(
    clients, monkeypatch, replicate_platform, descriptor,
):
    from test_mcp import _call_tool, mcp_session

    descriptor(max_age=60)
    script = Script({"id": "t-old"}, {"oops": 1})
    expired = await _submit(clients, monkeypatch, script)
    expired_id = expired.headers["X-Treg-Call-Id"]
    unpollable = (await clients.post(f"/call/{EP}", json=SUBMISSION)).headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        row = await db.get(CallTask, expired_id)
        row.created_at -= timedelta(seconds=61)
        await db.commit()
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        cases = {"expired": expired_id, "task_not_pollable": unpollable, "task_not_found": "unknown-call"}
        for error, call_id in cases.items():
            view = await _call_tool(client, "task_status", {"call_id": call_id}, token)
            assert view["state"] == "error" and view["error"] == error and view["call_id"] == call_id
            assert view["detail"] and view["hint"] and not {"poll_call_id", "retry_after_s"} & view.keys()
            if error == "task_not_found":
                assert all(key in view["hint"] for key in ("call_id", "async_task.task_id", "async_task.poll_call"))
            elif error == "task_not_pollable":
                assert f"call_result(call_id={call_id!r})" in view["hint"]
            else:
                assert "Stop polling" in view["hint"] and "call_result" not in view["hint"]
    assert len(script.seen) == 2


async def test_team_mcp_task_status_telemetry_omits_unverified_caller_call_id(
    clients, monkeypatch, replicate_platform, posthog_events,
):
    from test_mcp import _call_tool, mcp_session
    from treg import mcp as treg_mcp

    unpollable = (await _submit(clients, monkeypatch, Script({"oops": 1}))).headers["X-Treg-Call-Id"]
    token = clients.headers["X-Treg-Token"]
    unauth = (await treg_mcp.task_status("caller-value-unauth", ctx=SimpleNamespace(headers={}))).structured_content
    assert unauth["state"] == "error" and unauth["call_id"] == "caller-value-unauth"
    async with mcp_session(clients) as client:
        for bad_id, auth in (
            ("../caller-value", token),
            ("caller-value@example.com", token),
            ("caller-value-org", "invalid-token"),
        ):
            res = await _call_tool(client, "task_status", {"call_id": bad_id}, auth)
            assert res["state"] == "error" and res["call_id"] == bad_id
        res_409 = await _call_tool(client, "task_status", {"call_id": unpollable}, token)
        assert res_409["state"] == "error" and res_409["error"] == "task_not_pollable"

    events = await posthog_events("mcp_task_status_called")
    assert [ev["properties"]["outcome"] for ev in events] == [
        "error:not_authenticated", "error:invalid_call_id", "http:404", "error:org_error", "http:409",
    ]
    for ev in events[:4]:
        assert ev["properties"]["call_ref"] is None
        assert "caller-value" not in json.dumps(ev["properties"])
    assert events[4]["properties"]["call_ref"] == unpollable


async def test_team_mcp_task_status_respects_pin_and_end_user_ownership(
    clients, monkeypatch, replicate_platform,
):
    from test_mcp import _call_tool, mcp_session
    from test_tag_billing import _mint_agent, _org_id
    from treg.models import EndUser, Org

    org_id = await _org_id(clients)
    team_token = clients.headers["X-Treg-Token"]
    pin = await _mint_agent(clients, org_id, "owner-pin", pinned_tags={"project": "a"})
    other_pin = await _mint_agent(clients, org_id, "other-pin", pinned_tags={"project": "b"})
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.end_users_enabled = True
        db.add_all([EndUser(org_id=org_id, external_id=name) for name in ("owner", "other")])
        await db.commit()

    async def submit(task_id, headers):
        script = Script({"id": task_id}, {"status": "succeeded", "output": task_id})
        monkeypatch.setattr(call_service, "relay", script)
        submitted = await clients.post(f"/call/{EP}", json=SUBMISSION, headers=headers)
        assert submitted.status_code == 201, submitted.text
        return {"call_id": submitted.headers["X-Treg-Call-Id"]}, script

    pinned, pinned_script = await submit("t-pinned", {"X-Treg-Token": pin})
    owned, owner_script = await submit("t-owner", {"X-Treg-End-User": "owner"})
    async with mcp_session(clients) as client:
        monkeypatch.setattr(call_service, "relay", pinned_script)
        wrong_pin = await _call_tool(client, "task_status", pinned, other_pin)
        assert wrong_pin["error"] == "task_not_found" and len(pinned_script.seen) == 1
        assert (await _call_tool(client, "task_status", pinned, pin))["result"] == "t-pinned"

        monkeypatch.setattr(call_service, "relay", owner_script)
        client.headers["X-Treg-End-User"] = "other"
        wrong_user = await _call_tool(client, "task_status", owned, team_token)
        assert wrong_user["error"] == "task_not_found" and len(owner_script.seen) == 1
        client.headers["X-Treg-End-User"] = "owner"
        done = await _call_tool(client, "task_status", owned, team_token)
    assert done["state"] == "succeeded" and done["result"] == "t-owner"
    assert "x-treg-end-user" not in owner_script.seen[-1][1]
    await audit.drain()
    async with session_maker() as db:
        user_id = (await db.execute(select(EndUser.id).where(
            EndUser.org_id == org_id, EndUser.external_id == "owner"))).scalar_one()
        poll = (await db.execute(select(CallRecord).where(
            CallRecord.org_id == org_id, CallRecord.kind == "async_poll",
            CallRecord.end_user_id == user_id))).scalar_one()
        assert poll.status_code == 200


async def test_service_strips_spoofed_reserved_micro_header_on_unmetered_call(clients, monkeypatch):
    await clients.post("/tools", json={"name": "spoof", "base_url": "http://upstream",
                                       "auth": {"kind": "bearer", "secret_name": "spoof"}})
    await clients.post("/secrets", json={"name": "spoof", "value": "S"})

    async def spoofed(*args, **kwargs):
        async def stream():
            yield b'{"ok":true}'

        async def close():
            return None

        return UpstreamResponse(
            200,
            ((b"content-type", b"application/json"), (b"x-treg-reserved-micro", b"999999")),
            stream(),
            close,
        )

    monkeypatch.setattr(call_service, "relay", spoofed)
    r = await clients.get("/call/spoof/ping")
    assert r.status_code == 200
    assert "x-treg-reserved-micro" not in {k.lower() for k in r.headers}
