"""MCP's catalog, account, feedback and history tools run treg's own code as the member the bearer
proves, without a request to treg's own HTTP API."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from test_mcp_directory import _call_tool, _rpc, paired_mcp_session
from test_sponsored_call import _statements
from treg import analytics, mcp, mcp_calls
from treg.application import callers
from treg.bootstrap_handlers import SATURATED
from treg.ids import PG_INT64_MAX
from treg.infra import org_traffic

TOOLS = [
    ("catalog_get", {"endpoint_id": "exa.web.search.deep"}, "endpoint"),
    ("catalog_get", {"endpoint_id": "no.such.endpoint"}, "error"),
    ("catalog_search", {"query": "find work email"}, "results"),
    ("balance", {}, "balance_micro"),
    ("my_tools", {}, "tools"),
    ("resources_list", {}, "resources"),
    ("call_result", {}, "calls"),
    ("call_result", {"call_id": "no-such-call"}, "error"),
    ("task_status", {"call_id": "no-such-call"}, "error"),
    ("feedback", {"category": "other", "message": "direct"}, "feedback_id"),
    ("review", {"call_id": "no-such-call", "usefulness": "useful"}, "detail"),
    ("mark", {"call_id": "no-such-call", "basis": "user_said", "items": [{"verdict": "wrong"}]}, "detail"),
    ("catalog_request", {"capability": "weather forecasts for farms"}, "id"),
]


@pytest.fixture
def internal_requests(monkeypatch):
    seen = []
    original = httpx.ASGITransport.handle_async_request

    async def recording(transport, request):
        seen.append(request.url.path)
        return await original(transport, request)

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", recording)
    return seen


@pytest.mark.parametrize(("tool", "args", "answer"), TOOLS)
async def test_a_tool_answers_without_treg_s_http_api(clients, internal_requests, tool, args, answer):
    async with paired_mcp_session() as session:
        internal_requests.clear()
        out = await _call_tool(session, tool, args, clients.headers["X-Treg-Token"], path="/mcp/")
    assert answer in out, out
    assert [path for path in internal_requests if not path.startswith("/mcp")] == []


@pytest.mark.parametrize(("tool", "args"), [
    ("call", {"endpoint_id": "exa.web.search.deep"}),
    ("call_media", {"endpoint_id": "fishaudio.tts.s2-1-pro", "body": {}}),
    *((tool, args) for tool, args, _ in TOOLS if tool != "catalog_search"),
    ("hub_mine", {}),
    ("hub_create", {"manifest": {}, "check": {}, "readme": "check"}),
])
async def test_pool_timeout_on_first_db_access(clients, monkeypatch, posthog_events, tool, args):
    error = PoolTimeoutError("QueuePool limit reached")
    faults, traffic, unstarted = [], [], []

    def busy():
        raise error

    monkeypatch.setattr(mcp, "session_maker", busy)
    monkeypatch.setattr(callers, "session_maker", busy)
    monkeypatch.setattr(analytics, "capture_fault", lambda exc, *, component: faults.append((exc, component)))
    monkeypatch.setattr(org_traffic, "_emit", lambda event, fields: traffic.append(fields) if event == "request" else None)
    monkeypatch.setattr(mcp_calls, "record_unstarted", lambda status, **kw: unstarted.append((status, kw["call_ref"])))
    async with paired_mcp_session() as session:
        response = await _rpc(session, "tools/call", {"name": tool, "arguments": args},
                              clients.headers["X-Treg-Token"], path="/mcp/")
    assert "QueuePool" not in response.text
    result = response.json()["result"]
    assert faults == [(error, "db_pool")]
    is_call = tool in ("call", "call_media")
    for out in (json.loads(result["content"][0]["text"]), result["structuredContent"]):
        if tool == "task_status":
            assert out["state"] == "error" and out["error"] == "task_status_failed"
            assert out["retry_after_s"] == 2 and out["detail"] == SATURATED["detail"]
            continue
        assert out["whose_error"] == "treg" and out["retry_after"] == "2"
        body = out["body"] if is_call else out
        assert body["treg_saturated"] is True and body["detail"] == SATURATED["detail"]
        assert out.get("status", out.get("status_code")) == 503
    if is_call:
        call_id = result["structuredContent"]["call_id"]
        assert call_id and unstarted == [(503, call_id)]
        [line] = traffic
        assert (line["adapter"], line["status"], line["failure_kind"], line["call_ref"]) == (
            tool, 503, "db_pool", call_id)
        [intake] = await posthog_events("call_intake_failed")
        assert intake["properties"]["failure_kind"] == "db_pool"
        [rendered] = await posthog_events("mcp_answer_rendered")
        p = rendered["properties"]
        assert p["delivery_mode"] == "error" and p["sample_weight"] == 1.0
        assert p["call_ref"] == call_id and p["payload_bytes"] == len(response.content)
    else:
        assert not traffic and not unstarted


async def test_catalog_search_fails_open_when_db_pool_is_busy(clients, monkeypatch):
    error = PoolTimeoutError("QueuePool limit reached")
    faults = []

    def busy():
        raise error

    monkeypatch.setattr(mcp, "session_maker", busy)
    monkeypatch.setattr(callers, "session_maker", busy)
    monkeypatch.setattr(analytics, "capture_fault", lambda exc, *, component: faults.append((exc, component)))
    async with paired_mcp_session() as session:
        response = await _rpc(session, "tools/call", {
            "name": "catalog_search", "arguments": {"query": "find work email", "limit": 2},
        }, clients.headers["X-Treg-Token"], path="/mcp/")
    assert "QueuePool" not in response.text
    assert faults == [(error, "db_pool")]
    assert not response.json()["result"].get("isError")
    out = response.json()["result"]["structuredContent"]
    assert out["results"] and out.get("error") is None


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_oauth_grant_is_resolved_once_per_call(clients, monkeypatch, tool):
    from test_mcp_oauth import _grant

    token, _ = await _grant(clients, "one-grant@example.test")
    resolve = AsyncMock(wraps=mcp._grant)
    monkeypatch.setattr(mcp, "_grant", resolve)
    async with paired_mcp_session() as session:
        out = await _call_tool(session, tool, {"endpoint_id": "absent/test", "body": {}}, token, path="/mcp/")
    assert out["status"] == 404
    resolve.assert_awaited_once()


@pytest.mark.parametrize("row_id", [9_999_999_999, 2**64])
async def test_out_of_range_row_ids_do_not_bind_integer_columns(clients, row_id):
    token = clients.headers["X-Treg-Token"]
    mark = {"call_id": "some-call", "basis": "user_said", "items": [], "replaces": row_id}
    with _statements() as sql:
        async with paired_mcp_session() as session:
            history = await _call_tool(session, "call_result", {"call_id": str(row_id)}, token, path="/mcp/")
            correction = await _call_tool(session, "mark", mark, token, path="/mcp/")
        response = await clients.post("/marks", json=mark)
    assert history["detail"] == {"detail": "no call with that id"}
    assert response.status_code == 404
    assert correction == response.json()
    assert "replaces must name an earlier mark" in correction["detail"]
    # A mark id is 32-bit; a call record id is 64-bit, so only a number past that range is not one.
    assert not any("from callmark" in query for query in sql)
    assert any("callrecord.id =" in query for query in sql) == (row_id <= PG_INT64_MAX)


@pytest.mark.parametrize(("tool", "args"), [("call", {"endpoint_id": "exa.web.search.deep"}), ("my_tools", {})])
async def test_a_call_reads_no_signup_credit_state(clients, monkeypatch, tool, args):
    """The state is for `/auth/me`, team creation and the balance answer, never the call path."""
    from treg.application import auth
    from treg.domain.identity import promotions
    seen = []

    async def recording(*a, **kw):
        seen.append(tool)
    monkeypatch.setattr(auth, "signup_credit_state", recording)
    monkeypatch.setattr(promotions, "signup_credit_state", recording)
    async with paired_mcp_session() as session:
        out = await _call_tool(session, tool, args, clients.headers["X-Treg-Token"], path="/mcp/")
    assert out and seen == []
