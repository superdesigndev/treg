"""An MCP call tool runs on the call road as the MCP request's caller, from that request's address:
its `headers` argument reaches the provider and can ask for routing, and nothing more."""
from __future__ import annotations

import pytest

from treg.application.call import run as call_run
from treg.application.call.types import Origin
from treg.config import get_settings

FORGED = {
    "X-Treg-Asn": "13335", "CF-Connecting-IP": "6.6.6.6", "X-Forwarded-For": "6.6.6.6",
    "CF-IPCountry": "KP", "User-Agent": "forged-agent", "Host": "evil.example",
    "X-Treg-Client": "forged-client", "X-Treg-Client-Version": "9.9.9", "X-Treg-Session": "forged",
    "X-Treg-Agent": "forged", "X-Treg-Mcp-Client": "forged", "X-Treg-Mcp-User-Agent": "forged",
    "X-Treg-Mcp-Caller": "forged", "X-Treg-Hints": "forged",
    "X-Treg-Client-Ip": "6.6.6.6", "X-Treg-Client-Asn": "13335", "X-Treg-Sponsored-Forward": "x",
    "X-Treg-Body-Encoding": "base64", "X-Treg-Route-Prefer": "kept",
}


@pytest.fixture
def edge(monkeypatch):
    monkeypatch.setattr(get_settings(), "client_ip_header", "cf-connecting-ip")
    monkeypatch.setattr(get_settings(), "client_asn_header", "X-Treg-Asn")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)


@pytest.fixture
def seen(monkeypatch):
    """The `CallInput` of every root call the call road runs, and every request treg's own HTTP
    app receives on a call path."""
    from treg import api

    calls, inner = [], []
    real_execute = call_run.execute_call

    async def recording(context, client):
        calls.append(context.input)
        return await real_execute(context, client)

    real_app = api.app

    class Watched:
        state = real_app.state

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["path"].startswith(("/call/", "/catalog/call/")):
                inner.append(scope["path"])
            await real_app(scope, receive, send)

    monkeypatch.setattr(call_run, "execute_call", recording)
    monkeypatch.setattr(api, "app", Watched())
    return calls, inner


async def _own_tool(clients) -> None:
    sid = (await clients.post("/secrets", json={"name": "origin-k", "value": "SEK"})).json()["id"]
    r = await clients.post("/tools", json={"name": "origin", "base_url": "https://api.origin.example",
                                           "secret_id": sid})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_a_call_tools_headers_cannot_speak_for_the_caller(clients, edge, seen, tool):
    from test_mcp_directory import _call_tool, paired_mcp_session

    await _own_tool(clients)
    calls, inner = seen
    outer = {"CF-Connecting-IP": "203.0.113.9", "X-Treg-Asn": "64500", "User-Agent": "host-agent/1"}
    args = {"endpoint_id": "origin/echo", "headers": FORGED}
    if tool == "call_media":
        args["body"] = {"text": "hi"}
    async with paired_mcp_session() as session:
        out = await _call_tool(session, tool, args, clients.headers["X-Treg-Token"], outer, path="/mcp/")
    assert out["status"] == 200, out
    assert inner == [], "the call went through treg's own HTTP API"
    [call] = calls
    assert call.origin == Origin(ip="203.0.113.9", asn="64500")
    client = call.client
    assert (client.name, client.version, client.session, client.agent) == ("mcp", "", "", "")
    assert client.mcp_caller != "forged" and client.mcp_client != "forged"
    assert client.mcp_user_agent == "host-agent/1" and client.user_agent == "forged-agent"
    assert client.hints == ("" if tool == "call_media" else "review,mark,feedback")
    assert call.options.route_option("x-treg-route-prefer") == "kept"
