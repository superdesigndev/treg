"""MCP's catalog, account, feedback and history tools run treg's own code as the member the bearer
proves, without a request to treg's own HTTP API."""
from __future__ import annotations

import httpx
import pytest

from test_mcp_directory import _call_tool, paired_mcp_session

TOOLS = [
    ("catalog_get", {"endpoint_id": "exa.web.search.deep"}, "endpoint"),
    ("catalog_get", {"endpoint_id": "no.such.endpoint"}, "error"),
    ("catalog_search", {"query": "find work email"}, "results"),
    ("balance", {}, "balance_micro"),
    ("my_tools", {}, "tools"),
    ("resources_list", {}, "resources"),
    ("call_result", {}, "calls"),
    ("call_result", {"call_id": "no-such-call"}, "error"),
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
