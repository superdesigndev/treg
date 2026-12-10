"""`/tasks/{call_id}`: the task an async call started, read and polled for the team that made it."""

from __future__ import annotations

import copy
import gzip
import json
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlmodel import select

from conftest import verified_signup
from test_asynctasks import EP, _response, replicate_platform  # noqa: F401
from test_bounceban_async import (  # noqa: F401
    TASK, VERIFYING, Upstream, _finished, bounceban_on, fast_polls,
)

from treg import audit
from treg.application import tasks as tasks_app
from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord, CallRecord, CallTask, Hold, LedgerEntry

SUBMISSION = {"input": {"prompt": "A red kite over a beach.", "num_outputs": 1,
                        "aspect_ratio": "1:1", "output_format": "webp"}}


class Script:
    """A provider: the submission answer first, then each poll's answer (the last repeats)."""

    def __init__(self, submission: UpstreamResponse | dict, *polls: dict | tuple[int, object]):
        self.submission = submission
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
        return _response(status, document)


def _descriptor(**changes) -> dict:
    return copy.deepcopy(catalog_store.load().by_id[EP]["async"]) | changes


@pytest.fixture
def descriptor(monkeypatch):
    """Replace EP's async descriptor for one test."""
    def use(**changes) -> dict:
        value = _descriptor(**changes)
        monkeypatch.setitem(catalog_store.load().by_id[EP], "async", value)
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
    script = Script({"id": "t-mcp-hold", "status": "starting"})
    monkeypatch.setattr(call_service, "relay", script)

    http = await clients.post(f"/call/{EP}", json=SUBMISSION)
    assert http.status_code == 201
    assert http.headers["X-Treg-Cost-Micro"] == "3000"
    assert http.headers["X-Treg-Reserved-Micro"] == "3000"

    script2 = Script({"id": "t-mcp-hold-2", "status": "starting"},
                     {"id": "t-mcp-hold-2", "status": "processing"})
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
        assert "Wait 2 seconds" in task["hint"] and "call_result" in task["hint"]
        polled = await _call_tool(client, "call", json.loads(task["poll_call"]), token)
    assert polled["status"] == 200 and polled["body"]["status"] == "processing"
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
    from test_mcp import _call_tool, mcp_session

    descriptor(poll={"url_from": "urls.get", "url_hosts": ["api.replicate.com"], "interval": 12},
               max_age=90, result={"path": "output", "ttl_note": "Fetch within one hour."})
    document = {"id": "t-url", "urls": {"get": "https://api.replicate.com/v1/predictions/t-url"}}
    monkeypatch.setattr(call_service, "relay", Script(document))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        receipt = await _call_tool(client, "call_media", {"endpoint_id": EP, "body": SUBMISSION}, token)
    task = receipt["async_task"]
    assert task["state"] == "pending" and task["task_id"] == "t-url"
    assert (task["retry_after_s"], task["max_wait_s"], task["ttl_note"]) == (12, 90, "Fetch within one hour.")
    assert "poll_call" not in task and "dynamic poll URL" in task["hint"]
    assert receipt["body"] == document


@pytest.mark.parametrize("header", [b"{", b"[]", b'{"id_from":"id","poll":42}', None])
async def test_team_mcp_omits_async_receipt_for_invalid_descriptor_or_missing_id(
        clients, monkeypatch, replicate_platform, header):
    from test_mcp import _call_tool, mcp_session
    from treg.routers import call as call_routes

    document = {"status": "starting"}
    if header is not None:
        document["id"] = "t-malformed"

        def attach(upstream, context, rest):
            upstream.raw_headers += ((b"x-treg-async", header),)

        monkeypatch.setattr(call_routes, "_attach_async_descriptor", attach)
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
        monkeypatch.setattr(catalog_results, "fails_expect", lambda endpoint_id, body: "tasks.0.status_code=40501")
    monkeypatch.setattr(call_service, "relay", Script(document))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        result = await _call_tool(client, "call", {"endpoint_id": EP, "body": SUBMISSION}, token)
    assert result["status"] == 201 and result["body"] == document
    assert "async_task" not in result


async def test_v2_deferred_call_keeps_its_wire_contract(clients, monkeypatch, bounceban_on):
    import jsonschema
    from test_mcp_directory import _rpc, directory_session

    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING))
    endpoint_id = "bounceban.people.email.verify"
    params = {"email": "dev@bounceban.com"}
    http = await clients.get(f"/call/{endpoint_id}", params=params)
    assert http.headers["X-Treg-Async"] and http.headers["X-Treg-Reserved-Micro"]
    token = clients.headers["X-Treg-Token"]
    async with directory_session() as client:
        tools = (await _rpc(client, "tools/list", token=token)).json()["result"]["tools"]
        schema = next(tool["outputSchema"] for tool in tools if tool["name"] == "catalog_call_read")
        response = await _rpc(client, "tools/call", {
            "name": "catalog_call_read", "arguments": {"endpoint_id": endpoint_id, "params": params},
        }, token)
    receipt = response.json()["result"]["structuredContent"]
    jsonschema.validate(receipt, schema)
    assert receipt["status"] == 200 and receipt["body"] == VERIFYING
    assert receipt["cost_usd"] == int(http.headers["X-Treg-Cost-Micro"]) / 1_000_000
    assert {"async_task", "reserved_usd"}.isdisjoint(receipt)
    assert {"async_task", "reserved_usd"}.isdisjoint(schema["properties"])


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
        poll = json.loads(task["poll_call"])
        assert poll == {
            "endpoint_id": "bounceban.people.email.verify.status", "method": "GET", "params": {"id": TASK},
        }
        polled = await _call_tool(client, "call", poll, token)
    assert polled["status"] == 200 and polled["body"] == VERIFYING
    assert "settlement in the background" in task["hint"] and "call_result" not in task["hint"]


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
