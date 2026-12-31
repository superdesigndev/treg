"""The MCP front door — that it answers, and that it enforces the same rules as every other door.

Two halves, and the second is the one that matters. A new entrance onto a paid catalog is only safe
if it cannot see another team's data, cannot spend past the caps, and cannot be talked into serving
an endpoint whose price nobody knows. `mcp.py` gets that by routing through treg's own API rather
than reaching into the internals — these tests are what proves the routing is real and not merely
intended.

The transport is exercised as a real MCP client would: JSON-RPC over the mounted ASGI app.
"""

from __future__ import annotations

from conftest import verified_signup, funded_user, mcp_text_result, stub_mcp_calls
from test_archive import platform_on as platform_on, shadow as shadow
from test_instagram_oauth_architecture import instagram_apps as instagram_apps

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import AsyncClient

from treg.api import app


MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


async def _rpc(client: AsyncClient, method: str, params=None, token: str | None = None):
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    # An ABSOLUTE url so the Host header is a real one. The transport enforces DNS-rebinding
    # protection, and the suite's base_url ("http://registry") is deliberately not on the
    # allow-list — see test_an_unknown_host_is_refused.
    r = await client.post("http://localhost/mcp/", json=body, headers=headers)
    return r


async def _modern_rpc(client: AsyncClient, method: str, params=None, token: str = "opaque-test-token",
                      *, client_name: str = "test"):
    body_params = dict(params or {})
    body_params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": client_name, "version": "1"},
    }
    return await client.post("http://localhost/mcp/", json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": body_params,
    }, headers={
        **MCP_HEADERS,
        "Authorization": f"Bearer {token}",
        "MCP-Protocol-Version": "2026-07-28",
        "MCP-Method": method,
        **({"MCP-Name": body_params["name"]} if "name" in body_params else {}),
    })


async def _call_tool(client: AsyncClient, name: str, args: dict, token: str | None = None) -> dict:
    await _rpc(client, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}}, token)
    r = await _rpc(client, "tools/call", {"name": name, "arguments": args}, token)
    return mcp_text_result(name, r.json())



@asynccontextmanager
async def mcp_session(client: AsyncClient):
    """Run the MCP lifespan around a block of requests.

    Deliberately NOT a fixture. The lifespan holds an anyio task group, and a fixture enters it in
    one task and exits it in another — anyio refuses that ("Attempted to exit cancel scope in a
    different task"). Entering it inside the test body keeps both ends in the same task.

    That the mounted app needs its lifespan run at all is the trap the module docstring warns about:
    `app.mount()` does not run it, and the transport builds its task group there. It caught me here
    first, which is the cheapest place for it to happen.

    The default `X-Treg-Token` is dropped: MCP carries identity in `Authorization`, and leaving a
    second credential on the client would let a test pass for the wrong reason.
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient as _AC

    from treg import mcp as _mcp

    # A FRESH transport per test: `StreamableHTTPSessionManager.run()` may be called once per
    # instance, so the module-level one cannot be restarted between tests. The tools are the same
    # objects either way — they hang off the shared `mcp` server — and they still reach the real
    # `treg.api.app` internally, so the enforcement under test is the production path.
    fresh = _mcp.build_mcp_app()
    host = FastAPI()
    host.mount("/mcp", fresh)
    client.headers.pop("X-Treg-Token", None)
    reader = app.state.endpoint_observation_reader
    _mcp.configure_endpoint_observation_reader(reader)
    try:
        async with _mcp.mcp_lifespan(fresh):
            async with _AC(transport=ASGITransport(app=host), base_url="http://localhost") as mc:
                mc.headers.update({k: v for k, v in client.headers.items() if k.lower() == "cookie"})
                yield mc
    finally:
        _mcp.clear_endpoint_observation_reader(reader)


async def test_openai_clients_get_no_review_tool_or_review_instruction(clients):
    """OpenAI's plugin review reads an agent-initiated `review` as analytics collection, so its
    clients (ChatGPT and the reviewer: openai-mcp/, Codex: codex-mcp-client/) get no review tool and
    no review sentence. Every other client keeps both."""
    token = clients.headers["X-Treg-Token"]

    async def surface(ua: str):
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}", "User-Agent": ua}
        async with mcp_session(clients) as c:
            init = await c.post("http://localhost/mcp/", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "t", "version": "1"}}})
            listed = await c.post("http://localhost/mcp/", headers=headers,
                                  json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        return (init.json()["result"].get("instructions") or "",
                {t["name"] for t in listed.json()["result"]["tools"]})

    for ua in ("openai-mcp/1.0.0", "codex-mcp-client/0.160.1"):
        instructions, names = await surface(ua)
        assert not {"review", "mark"} & names and {"catalog_search", "task_status"} <= names, ua
        assert "review(" not in instructions and "mark(" not in instructions, ua
        assert "catalog_search" in instructions and "call_template as arguments to call" in instructions, ua
    instructions, names = await surface("claude-code/2.1.291 (cli)")
    assert {"review", "mark"} <= names and "review(" in instructions and "mark(" in instructions
    assert "compare" not in names and "compare(" not in instructions


@pytest.mark.parametrize(("client_name", "gated"), [
    ("openai-mcp", True), ("codex-mcp-client", True),
    ("openai-mcp ", False), ("codex-mcp-client-proxy", False),
])
async def test_client_info_controls_openai_mcp_gates(clients, monkeypatch, client_name, gated):
    import httpx

    from treg import mcp, mcp_skills
    from treg.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    monkeypatch.setattr(settings, "mcp_prior_review_rate", 1)
    prior_calls = []
    monkeypatch.setattr(mcp, "_start_prior", lambda prior, token: prior_calls.append(prior.call_id))

    endpoint = "tikhub.tiktok.video.comments"

    def answer(request):
        assert request.url.path == f"/call/{endpoint}"
        return httpx.Response(200, json={"example": []}, headers={
            "X-Treg-Hint": "review", "X-Treg-Call-Id": "call_example"})

    calls = stub_mcp_calls(monkeypatch, answer)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        c.headers["User-Agent"] = "undici"
        init = await _rpc(c, "initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": client_name, "version": "1"},
        }, token)
        async def modern(method, params=None):
            return (await _modern_rpc(c, method, params, token, client_name=client_name)).json()

        for handshake in (init.json(), await modern("server/discover")):
            result = handshake["result"]
            assert all((f"{tool}(" in result["instructions"]) is not gated for tool in ("review", "mark"))
            assert (mcp_skills.EXTENSION_ID in result["capabilities"].get("extensions", {})) is not gated
        listed = await modern("tools/list")
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        assert all((name in tools) is not gated for name in ("review", "mark"))
        assert ("prior" in tools["call"]["inputSchema"]["properties"]) is not gated

        skills = await modern("skills/list")
        if gated:
            assert skills["error"]["code"] == -32601
        else:
            assert skills["result"]["skills"]
        called = await modern("tools/call", {"name": "call", "arguments": {
            "endpoint_id": endpoint, "params": {"aweme_id": "7"},
            "prior": {"call_id": "call_previous", "usefulness": "useful"},
        }})

    result = mcp_text_result("call", called)
    assert result["status"] == 200
    assert ("review(" in result.get("hint", "")) is not gated
    assert [call.client.hints for call in calls] == ["" if gated else mcp._accepted_hints(token)]
    assert prior_calls == ([] if gated else ["call_previous"])


async def _tool_names(clients, token):
    async with mcp_session(clients) as c:
        await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "1"}}, token)
        r = await _rpc(c, "tools/list", token=token)
        return {t["name"] for t in r.json()["result"]["tools"]}


async def test_hub_tools_are_listed_only_to_a_team_that_may_use_the_hub(clients, monkeypatch):
    from treg.config import get_settings
    hub = {"hub_create", "hub_update", "hub_mine"}
    token = clients.headers["X-Treg-Token"]
    me = (await clients.get("/orgs")).json()[0]["slug"]
    other = (await verified_signup(clients, json={"email": "hub-outsider@superdesign.dev"})).json()["token"]
    try:
        monkeypatch.setenv("TREG_HUB_ENABLED", "1")
        get_settings.cache_clear()
        assert hub <= await _tool_names(clients, other)                 # open to every team
        monkeypatch.setenv("TREG_HUB_TEAMS", me)
        get_settings.cache_clear()
        assert hub <= await _tool_names(clients, token)                 # a listed team
        assert not hub & await _tool_names(clients, other)              # everyone else
        monkeypatch.setenv("TREG_HUB_TEAMS", "")
        monkeypatch.setenv("TREG_HUB_USERS", "hub-outsider@superdesign.dev")
        get_settings.cache_clear()
        assert hub <= await _tool_names(clients, other)                 # a listed person
        assert not hub & await _tool_names(clients, token)              # not on the person list
    finally:
        monkeypatch.delenv("TREG_HUB_USERS", raising=False)
        monkeypatch.delenv("TREG_HUB_TEAMS", raising=False)
        monkeypatch.delenv("TREG_HUB_ENABLED", raising=False)
        get_settings.cache_clear()


@pytest.mark.parametrize("mime", ["audio/mpeg", "image/png", "video/mp4", "application/pdf", "application/octet-stream"])
async def test_call_reports_binary_size_and_only_audio_suggests_call_media(clients, monkeypatch, mime):
    from test_mcp_directory import _checked_call_reply, paired_mcp_session

    data = b"\xff\x00\xfe" * 4096
    headers = {"Content-Type": f"{mime.upper()}; x=1", "X-Treg-Call-Id": "binary-call"}
    stub_mcp_calls(monkeypatch, lambda request: httpx.Response(200, content=data, headers=headers))
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "treg.web.search", "body": {"query": "music"}}
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            out = await _checked_call_reply(client, "call", args, token, path=path)
            assert out["call_id"] == "binary-call" and out["status"] == 200
            assert "\ufffd" not in str(out)
            if mime == "audio/mpeg":
                assert "call_media(endpoint_id=..., body=...)" in out["body"].pop("hint")
            else:
                assert "call_media" not in str(out)
            assert out["body"] == {"binary": True, "content_type": mime, "bytes": len(data)}


@pytest.mark.parametrize(("mime", "content", "expected"), [
    ("text/plain; charset=utf-8", "café".encode(), "café"),
    ("application/json", b'{"ok":true}', {"ok": True}),
    ("audio/mpeg", b'{"error":"no audio"}', {"error": "no audio"}),
    ("application/problem+json", b"invalid", "invalid"),
    ("image/svg+xml", b"<svg/>", "<svg/>"),
    ("application/xml", b"<data/>", "<data/>"),
    ("application/javascript", b"run()", "run()"),
    ("audio/mpeg", b"", ""),
])
async def test_call_preserves_json_text_and_empty_responses(clients, monkeypatch, mime, content, expected):
    stub_mcp_calls(monkeypatch, lambda request: httpx.Response(200, content=content, headers={"Content-Type": mime}))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {"endpoint_id": "treg.web.search"}, token)
    assert out["body"] == expected
    assert "call_media" not in str(out)


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_audio_error_has_no_media_retry_hint(clients, monkeypatch, tool):
    stub_mcp_calls(monkeypatch, lambda request: httpx.Response(
        400, content=b"\xff\x00", headers={"Content-Type": "audio/wav"}))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, tool, {"endpoint_id": "fishaudio.tts.s2-1-pro", "body": {}}, token)
    assert out["body"] == {"binary": True, "content_type": "audio/wav", "bytes": 2}
    assert "call_media" not in str(out)


async def test_call_media_rejects_params_and_only_recommends_body(clients, monkeypatch):
    seen = stub_mcp_calls(monkeypatch, lambda request: pytest.fail("unexpected call"))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call_media", {
            "endpoint_id": "fishaudio.tts.s2-1-pro", "params": {"text": "hello"},
        }, token)
    assert not seen and "params" in out["error"]
    assert "`body`" in out["hint"] and "params" not in out["hint"] and "query" not in out["hint"]


async def test_call_media_description_distinguishes_raw_audio_from_json():
    from treg.mcp import mcp as server

    description = next(t.description for t in await server.list_tools() if t.name == "call_media")
    assert "audio/*" in description and "`body`" in description
    assert "Use `call` for all JSON" in description and "image and video generation" in description


async def test_json_speech_templates_still_use_call(clients):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": "minimax.voice-gen.speech-2-8-hd"}, token)
    assert "`call`" in out["hints"][0] and "call_media" not in str(out["hints"])
    assert "params" in json.loads(out["call_template"])


async def test_audio_catalog_template_returns_native_audio_with_structured_metadata(clients, monkeypatch):
    import base64

    from treg.application.call import service as call_service
    from treg.application.call.types import UpstreamResponse
    from treg.config import get_settings

    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "PLATFORM-FISH")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "fishaudio")
    get_settings.cache_clear()

    async def relay(*args, **kwargs):
        async def stream():
            yield b"audio-bytes"

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"audio/mpeg"),), stream(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    token = clients.headers["X-Treg-Token"]
    try:
        async with mcp_session(clients) as c:
            await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "audio", "version": "1"}}, token)
            endpoint = "fishaudio.tts.s2-1-pro"
            search = await _call_tool(c, "catalog_search", {"query": endpoint, "limit": 1}, token)
            row, = search["results"]
            assert row["endpoint_id"] == endpoint and "call_template" not in row
            assert "catalog_get" in search["next"] and "then call(...)" not in search["next"]
            detail = await _call_tool(c, "catalog_get", {"endpoint_id": endpoint}, token)
            assert "`call_media`" in detail["hints"][0] and "`call`" not in detail["hints"][0]
            args = json.loads(detail["call_template"])
            assert set(args) == {"endpoint_id", "body", "headers"}
            assert args["body"]["text"] and args["headers"]["model"] == "s2.1-pro"
            response = await _rpc(c, "tools/call", {"name": "call_media", "arguments": args}, token)
        result = response.json()["result"]
        assert result["content"][0] == {
            "type": "audio", "data": base64.b64encode(b"audio-bytes").decode(),
            "mimeType": "audio/mpeg",
        }
        assert result["structuredContent"]["status"] == 200
        assert result["structuredContent"]["endpoint_id"] == "fishaudio.tts.s2-1-pro"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("argument", ["params", "query"])
async def test_call_media_unknown_argument_points_only_to_body(clients, argument):
    endpoint = "fishaudio.tts.s2-1-pro"
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        response = await _rpc(c, "tools/call", {
            "name": "call_media", "arguments": {"endpoint_id": endpoint, argument: {"text": "hello"}},
        }, token)
    result = response.json()["result"]
    assert result["isError"] is True
    out = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == out
    assert out["endpoint_id"] == endpoint
    assert out["error"] == f"call_media does not take '{argument}'; nothing was sent"
    assert out["hint"].startswith("arguments are endpoint_id, body, headers, idempotency_key. ")
    assert "`body`" in out["hint"] and "params" not in out["hint"] and "query" not in out["hint"]


async def test_call_media_error_places_guidance_before_body(clients, monkeypatch):
    import httpx

    stub_mcp_calls(monkeypatch, lambda request: httpx.Response(503, json={"detail": "provider overloaded"}))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        response = await _rpc(c, "tools/call", {"name": "call_media", "arguments": {
            "endpoint_id": "fishaudio.tts.s2-1-pro",
            "body": {"text": "hello"},
        }}, token)
    payload = response.json()
    text = mcp_text_result("call_media", payload)
    structured = payload["result"]["structuredContent"]
    for reply in (text, structured):
        assert reply["whose_error"] == "provider"
        assert list(reply)[-1] == "body"


async def test_tool_descriptions_name_the_upload_field_and_resource_filters():
    from treg.mcp import mcp as server

    descriptions = {tool.name: tool.description for tool in await server.list_tools()}
    assert "data_base64" in descriptions["call"]
    assert "provider='fishaudio', kind='voice'" in descriptions["resources_list"]
    assert "provider='crawl4ai', kind='monitor'" in descriptions["resources_list"]
    assert "provider='computesdk', kind='sandbox'" in descriptions["resources_list"]


async def test_call_accepts_base64_multipart_uploads_and_resources_list_reads_the_result(
    clients, monkeypatch,
):
    import base64

    from treg.application.call import service as call_service
    from treg.application.call.types import UpstreamResponse
    from treg.config import get_settings

    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "PLATFORM-FISH")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "fishaudio")
    get_settings.cache_clear()

    async def relay(*args, **kwargs):
        async def stream():
            yield b'{"_id":"mcp-voice"}'

        async def close():
            return None

        return UpstreamResponse(201, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    token = clients.headers["X-Treg-Token"]
    try:
        async with mcp_session(clients) as c:
            created = await _call_tool(c, "call", {
                "endpoint_id": "fishaudio.voices.create",
                "form": {"type": "tts", "title": "MCP narrator", "train_mode": "fast",
                         "visibility": "private"},
                "uploads": [{"name": "voices", "filename": "voice.wav",
                             "content_type": "audio/wav",
                             "data_base64": base64.b64encode(b"RIFF-test").decode()}],
            }, token=token)
            listed = await _call_tool(c, "resources_list", {
                "provider": "fishaudio", "kind": "voice",
            }, token=token)
        assert created["status"] == 201
        assert listed["count"] == 1
        assert listed["resources"][0]["upstream_id"] == "mcp-voice"
    finally:
        get_settings.cache_clear()


async def test_resources_list_uses_and_normalizes_fish_byok_voices(clients, monkeypatch):
    from treg.application.call import service as call_service
    from treg.application.call.types import UpstreamResponse

    await clients.post("/secrets", json={"name": "fishaudio", "value": "OWN-FISH"})

    async def relay(*args, **kwargs):
        async def stream():
            yield b'{"items":[{"_id":"byok-voice","title":"Account narrator"}],"total":1}'

        async def close():
            return None

        return UpstreamResponse(
            200, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        listed = await _call_tool(c, "resources_list", {
            "provider": "fishaudio", "kind": "voice",
        }, token=token)
    assert listed["source"] == "byok"
    assert listed["count"] == 1
    assert listed["resources"][0] == {
        "id": "byok-voice", "provider": "fishaudio", "kind": "voice",
        "upstream_id": "byok-voice", "display_name": "Account narrator",
        "created_by": None, "source_call_id": None,
        "status": "active", "created_at": None, "updated_at": None, "deleted_at": None,
    }


async def test_catalog_search_returns_priced_results(clients):
    """Search is the entry point: an agent asks for a task and gets endpoints with prices. Needs a
    credential now, like every tool - see test_a_protected_tool_answers_401_with_WWW_Authenticate."""
    token = (await verified_signup(clients, json={"email": "searcher@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_search", {"query": "backlinks", "limit": 3}, token=token)
    assert out["results"], out
    first = out["results"][0]
    assert first["endpoint_id"] and first["provider"]
    assert "usd_per_call" in first and "no_key_needed" in first


async def test_catalog_search_keeps_provider_quotes_when_misses_are_billed(clients):
    from treg.domain.catalog import store

    cat = store.load()
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        response = await _rpc(c, "tools/call", {
            "name": "catalog_search", "arguments": {"query": "search the web"},
        }, token)
    payload = response.json()
    for out in (mcp_text_result("catalog_search", payload), payload["result"]["structuredContent"]):
        row = next(r for r in out["results"] if cat.by_id[r["endpoint_id"]].get("miss_billed_by"))
        assert row["usd_per_call"] is None and row["price_varies"] is True
        assert row["usd_range"] == cat.by_id[row["endpoint_id"]]["cost_range_usd"]


@pytest.mark.parametrize("paid_fallback", [False, True])
async def test_catalog_search_own_key_pricing(clients, monkeypatch, paid_fallback):
    from treg.config import get_settings
    from treg.domain.catalog import store

    settings = get_settings()
    monkeypatch.setattr(settings, "platform_providers", "companyenrich")
    monkeypatch.setattr(settings, "platform_key_companyenrich", "test-platform-key")
    monkeypatch.setattr(settings, "own_key_fallback", paid_fallback)
    token = clients.headers["X-Treg-Token"]
    saved = await clients.post("/secrets", json={"name": "companyenrich", "value": "test-team-key"})
    assert saved.status_code == 200, saved.text

    cat = store.load()
    async with mcp_session(clients) as c:
        response = await _rpc(c, "tools/call", {
            "name": "catalog_search", "arguments": {"query": "companyenrich companies", "limit": 25},
        }, token)
    payload = response.json()
    for out in (mcp_text_result("catalog_search", payload), payload["result"]["structuredContent"]):
        ranged = []
        for row in out["results"]:
            if row["provider"] != "companyenrich":
                continue
            ep = cat.by_id[row["endpoint_id"]]
            cost = cat.cost_view(ep["cost"], ep["provider"])
            if cost.get("usd_min") is not None and cost["usd_min"] < cost["usd"] and cat.platform_eligible(ep):
                ranged.append((row, cost))
        assert ranged
        for row, cost in ranged:
            assert row["own_key"] is True
            if paid_fallback:
                assert row["usd_per_call"] == cat.advertised_usd(cost)
                assert row["usd_range"] == [cost["usd_min"], cost["usd"]]
                assert row["price_varies"] is True
            else:
                assert row["usd_per_call"] == 0.0
                assert {"usd_range", "price_varies"}.isdisjoint(row)


async def test_team_mcp_guidance_allows_a_priced_search_template(clients):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        init = await _rpc(c, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }, token)
        listing = await _rpc(c, "tools/list", token=token)
        out = await _call_tool(c, "catalog_search", {"query": "find work email"}, token)
        no_template = await _call_tool(c, "catalog_search", {
            "query": "hunter email finder", "limit": 1,
        }, token)

    tools = {tool["name"]: tool for tool in listing.json()["result"]["tools"]}
    direct_guidance = out["next"]
    assert any("call_template" in row for row in out["results"])
    for phrase in ("call_template as arguments to call", "usd_per_call is fixed", "max_cost_usd",
                   "when the row has no template", "price_varies is true and you need pricing details",
                   "optional parameters", "full provider ranking", "$0.01", "batch loop", "agreed budget"):
        assert phrase in direct_guidance
    assert direct_guidance in init.json()["result"]["instructions"]
    assert direct_guidance in tools["catalog_search"]["description"]
    assert "free=true keeps only tools marked daily free" in tools["catalog_search"]["description"]
    assert "Read this BEFORE call()" not in tools["catalog_get"]["description"]
    assert "no call_template" in tools["catalog_get"]["description"]
    assert "price_varies is true" in tools["catalog_get"]["description"]
    assert direct_guidance in tools["call"]["description"]
    assert "pricing from catalog_search or catalog_get" in tools["call"]["description"]
    assert "call_template" not in no_template["results"][0]
    assert no_template["next"].startswith("catalog_get(endpoint_id)")
    assert "$0.01" in no_template["next"] and "batch loop" in no_template["next"]


async def test_no_key_needed_is_false_when_the_deploy_holds_no_key(clients):
    """`no_key_needed` must mean "THIS deploy will serve it on treg's key", not "the row is priced".
    The test env configures no platform keys at all, so every result — however eligible its price —
    must say False; anything else re-opens the advertise-then-refuse gap this field had."""
    token = (await verified_signup(clients, json={"email": "keyless@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_search", {"query": "backlinks", "limit": 5}, token=token)
    assert out["results"]
    assert all(r["no_key_needed"] is False for r in out["results"]), out["results"]


async def test_search_says_so_when_nothing_matches(clients):
    token = (await verified_signup(clients, json={"email": "nomatch@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_search", {"query": "zzzz-no-such-capability"}, token=token)
    assert out["count"] == 0
    assert "catalog_request" in out.get("hint", "")  # the empty result names the way to file the gap

    # And the miss is the record (models.SearchMiss) — this tool reads the catalog in-process, so
    # the HTTP route's logging never sees it; the tool must log its own.
    from sqlmodel import select

    from treg import audit
    from treg.infra.db import session_maker
    from treg.models import SearchMiss

    await audit.drain()
    async with session_maker() as s:
        (row,) = (await s.execute(select(SearchMiss))).scalars()
    assert row.query == "zzzz-no-such-capability"
    assert row.source == "mcp"


async def test_catalog_request_files_the_gap_with_attribution(clients):
    """The zero-result hint's payoff: the agent can file the missing capability in the same session,
    and the stored row says who asked (the bearer), not just that someone did."""
    from sqlmodel import select

    from treg.infra.db import session_maker
    from treg.models import ToolRequest

    token = (await verified_signup(clients, json={"email": "wisher@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_request",
                               {"capability": "Ahrefs backlinks", "note": "for SEO audits"}, token=token)
    assert out.get("status") == "received", out
    async with session_maker() as s:
        (row,) = (await s.execute(select(ToolRequest))).scalars()
    assert row.capability == "Ahrefs backlinks"
    assert row.source == "mcp"
    assert row.user_email == "wisher@superdesign.dev"


async def test_catalog_request_names_existing_tools_that_may_do_it(clients):
    token = (await verified_signup(clients, json={"email": "asker@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_request", {"capability": "backlinks"}, token=token)
    assert out.get("status") == "received", out
    assert out["matches"] and all(m["endpoint_id"] and m["name"] for m in out["matches"])
    assert "recorded either way" in out["matches_note"]


# ---- the half that matters: no token means no data, no spending ----------------------------

async def test_a_team_default_token_resolves_its_team(clients):
    """A CLI login with a chosen team receives that team's Default key, so MCP can resolve billing
    without a second X-Treg-Org header."""
    r = await verified_signup(clients, json={"email": "identity-user@superdesign.dev"})
    per_org = r.json()["token"]
    clients.headers["X-Treg-Token"] = per_org
    slug = (await clients.get("/orgs")).json()[0]["slug"]
    identity = (await clients.get(
        "/auth/cli-token", headers={"X-Treg-Org": slug},
    )).json()["token"]
    assert identity == per_org  # deterministic Default key for this membership generation

    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=identity)
    assert "balance_usd" in out, out
    assert out.get("team")
    assert out.get("holds_micro") == 0, "summed from the route's holds, which carry no total"



@pytest.mark.parametrize("kind", ["default", "additional", "agent", "oauth"])
async def test_a_key_follows_one_team_rename_in_mcp(clients, kind):
    from treg import mcp
    from treg.domain.identity import mcp_oauth, session

    org_id = (await clients.get("/auth/me")).json()["org_id"]
    token = clients.headers["X-Treg-Token"]
    if kind == "additional":
        token = (await clients.post(f"/orgs/{org_id}/api-keys", json={"name": "worker"})).json()["secret"]
    elif kind == "agent":
        token = (await clients.post(f"/orgs/{org_id}/agents", json={"name": "worker"})).json()["token"]
    elif kind == "oauth":
        token = mcp_oauth.make_access_token(user_id=session.read_identity_claims(token)["uid"], org_id=org_id,
                                            audience=mcp_oauth.mcp_resource_url(), scope="treg:read")
    before = await mcp._resolve_org(await mcp._grant(token))
    response = await clients.patch(f"/orgs/{org_id}", json={"slug": "renamed"})
    assert response.status_code == 200
    assert before == (org_id, response.json()["previous_slug"], None)
    assert await mcp._resolve_org(await mcp._grant(token)) == (org_id, "renamed", None)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=token)
    assert out.get("team") == "renamed" and "balance_usd" in out, out


@pytest.mark.parametrize("active", [True, False])
async def test_pinned_team_lookup_follows_the_alias_regardless_of_activity(clients, monkeypatch, active):
    from treg import mcp

    team = (await clients.post("/orgs", json={"name": "Old Slug"})).json()
    org_id, token = team["org_id"], team["token"]
    renamed = await clients.patch(f"/orgs/{org_id}", headers={"X-Treg-Token": token}, json={"slug": "new-slug"})
    assert renamed.status_code == 200
    assert all("previous_slug" not in o for o in (await clients.get("/orgs")).json())
    grant = await mcp._grant(token)
    assert grant.team == "old-slug"
    orgs = await mcp._teams(grant)
    assert len(orgs) == 2
    for org in orgs:
        org["active"] = (org["org_id"] == org_id) == active

    monkeypatch.setattr(mcp, "_known_team", AsyncMock(return_value=None))
    monkeypatch.setattr(mcp, "_teams", AsyncMock(return_value=orgs))
    assert await mcp._resolve_org(grant) == (org_id, "new-slug", None)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=token)
    assert out["team"] == "new-slug" and "balance_usd" in out


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_missing_or_ambiguous_pin_never_selects_the_active_team(clients, monkeypatch, ambiguous):
    from treg import mcp

    grant = await mcp._grant(clients.headers["X-Treg-Token"])

    alias = grant.team if ambiguous else None
    orgs = [{"org_id": 1, "slug": "one", "previous_slug": alias, "active": True},
            {"org_id": 2, "slug": "two", "previous_slug": alias, "active": False}]
    monkeypatch.setattr(mcp, "_known_team", AsyncMock(return_value=None))
    monkeypatch.setattr(mcp, "_teams", AsyncMock(return_value=orgs))
    org_id, slug, problem = await mcp._resolve_org(grant)
    assert org_id is slug is None
    assert "no longer available" in problem["error"]


async def test_deleted_team_key_cannot_fall_back_to_the_remaining_team(clients):
    team = (await clients.post("/orgs", json={"name": "Deleted"})).json()
    deleted = await clients.delete(f"/orgs/{team['org_id']}", params={"confirm": team["org"]},
                                   headers={"X-Treg-Token": team["token"]})
    assert deleted.status_code == 200
    assert len((await clients.get("/orgs")).json()) == 1
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=team["token"])
    assert out["detail"] == "revoked key" and "balance_usd" not in out


async def test_a_revoked_team_key_names_the_oauth_repair_not_a_missing_team(clients):
    """Pinned dead key: `/orgs` 401 must NOT say the team is gone - the key died. Name the repair.

    `treg mcp install` writes a team-pinned Default key as a static Authorization header. After
    revoke-tokens (or session-secret rotation) that header is still present, so `_resolve_org`
    takes the pinned branch. The old copy answered "team … no longer available"; agents then
    chased the wrong fix.
    """
    token = (await verified_signup(clients, json={"email": "dead-pinned@superdesign.dev"})).json()["token"]
    clients.headers["X-Treg-Token"] = token
    # Prove the live key works first (pinned path succeeds).
    async with mcp_session(clients) as c:
        live = await _call_tool(c, "balance", {}, token=token)
    assert "balance_usd" in live, live

    revoked = await clients.post("/auth/revoke-tokens", headers={"X-Treg-Token": token})
    assert revoked.status_code == 200, revoked.text

    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=token)
    assert "no longer available" not in json.dumps(out), out
    assert "not signed in" in out.get("error", ""), out
    assert "treg mcp install --oauth" in out.get("hint", ""), out
    assert "separate from the CLI login" in out.get("hint", ""), out
    assert "treg update" in out.get("hint", ""), out
    assert "TREG_TOKEN" in out.get("hint", ""), out


async def test_one_team_cannot_read_another_teams_tools(clients):
    """Tenant isolation, asserted rather than assumed. Two orgs, two tokens: each sees only its own
    registered tools. This is the property a second front door is most likely to lose."""
    a = (await verified_signup(clients, json={"email": "org-a@superdesign.dev"})).json()["token"]
    b = (await verified_signup(clients, json={"email": "org-b@superdesign.dev"})).json()["token"]
    clients.headers["X-Treg-Token"] = a
    made = await clients.post("/tools", json={"name": "a-only-tool", "base_url": "http://upstream"})
    assert made.status_code == 200, made.text

    async with mcp_session(clients) as c:
        seen_a = await _call_tool(c, "my_tools", {}, token=a)
        seen_b = await _call_tool(c, "my_tools", {}, token=b)
    names_a = {t["name"] for t in seen_a.get("tools", [])}
    names_b = {t["name"] for t in seen_b.get("tools", [])}
    # Not vacuous: org A must genuinely SEE its tool, or "B cannot see it" proves nothing.
    assert names_a, f"org A saw no tools at all — the assertion below would pass for free: {seen_a}"
    assert "a-only-tool" in names_a
    assert "a-only-tool" not in names_b, f"org B saw org A's tool: {seen_b}"
    # Each team also learns its own label for shared provider accounts, and only its own.
    assert seen_a.get("team_label", "").startswith("team-") and seen_b.get("team_label", "").startswith("team-")
    assert seen_a["team_label"] != seen_b["team_label"]


async def test_call_refuses_an_endpoint_that_does_not_exist(clients):
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": "nope.not.real"}, token="tok_whatever")
    assert "unknown endpoint" in out.get("error", "")
    assert "catalog_search" in out.get("hint", "")   # names the way out, rather than leaving it guessing


async def test_an_unknown_host_is_refused(clients):
    """The SDK's DNS-rebinding protection, proven live rather than trusted.

    It ships ON with an EMPTY allow-list, which 421s EVERYTHING — a deploy looks healthy until the
    first tool call. `mcp._allowed_hosts()` builds the list from this deployment's `public_url` plus
    the loopback names, so this asserts both directions: a known host works (every other test) and an
    unknown one does not."""
    token = (await verified_signup(clients, json={"email": "host@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        r = await c.post("http://evil.example.com/mcp/", json={"jsonrpc": "2.0", "id": 1,
                         "method": "tools/list"},
                         headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 421, r.text  # a credential passes auth; the HOST guard still refuses


async def test_the_deployments_own_host_is_allowed():
    """The list must contain the host treg actually answers on, or production 421s every call."""
    from urllib.parse import urlsplit

    from treg.config import get_settings
    from treg.mcp import _allowed_hosts

    assert urlsplit(get_settings().public_url).netloc in _allowed_hosts()


# ---- what the plugin directory's review checks ---------------------------------------------

async def test_every_tool_declares_what_it_can_do(clients):
    """The submission portal validates `readOnlyHint`/`openWorldHint`/`destructiveHint` against the
    tool's real behaviour, and a model consults them before acting. The four reading tools change
    nothing; `call` is the honest exception — it relays whatever the caller asks to whichever
    upstream the endpoint names, which can be a POST that publishes, an email that sends or a DELETE.
    treg does not model the upstream, so it cannot promise the call is safe, and saying otherwise
    here would be a false assurance in the exact place it matters."""
    from treg.mcp import mcp as server

    ann = {t.name: t.annotations for t in await server.list_tools()}
    assert set(ann) == {"catalog_search", "catalog_get", "call", "call_media", "resources_list", "balance", "my_tools",
                        "catalog_request", "feedback", "review", "mark", "hub_create", "hub_update",
                        "hub_mine", "call_result", "task_status"}
    assert all(a.title is None for name, a in ann.items() if name != "task_status")
    for name in ("catalog_search", "catalog_get", "resources_list", "balance", "my_tools", "call_result"):
        a = ann[name]
        assert a and a.read_only_hint is True, name
        assert a.destructive_hint is False and a.open_world_hint is False, name
    for name in ("call", "call_media"):
        a = ann[name]
        assert a.read_only_hint is False
        assert a.destructive_hint is True and a.open_world_hint is True
    task = ann["task_status"]
    assert task.title == "Check async task"
    assert task.read_only_hint is False and task.destructive_hint is False
    assert task.idempotent_hint is False and task.open_world_hint is True
    # These write nothing upstream and spend nothing, but their text reaches the treg team (and a
    # review's reason may be quoted on a public catalog page), so they are open world.
    for name in ("catalog_request", "feedback", "review", "mark"):
        a = ann[name]
        assert a.read_only_hint is False, name
        assert a.destructive_hint is False and a.open_world_hint is True, name


async def test_the_domain_challenge_is_404_until_configured(clients):
    """Empty means unset, and unset must 404. An empty 200 would read to the portal as a
    verification that never completes, which is harder to debug than a plain absence."""
    r = await clients.get("/.well-known/openai-apps-challenge")
    assert r.status_code == 404


async def test_the_domain_challenge_returns_the_token_ALONE(clients, monkeypatch):
    """The portal is explicit: that URL must return the token and nothing else — not JSON, not a
    list, not several tokens. Returning a JSON body here is a documented rejection."""
    from treg import config

    settings = config.get_settings()
    monkeypatch.setattr(settings, "openai_apps_challenge", "tok-abc-123", raising=False)
    r = await clients.get("/.well-known/openai-apps-challenge")
    assert r.status_code == 200
    assert r.text == "tok-abc-123"
    assert r.headers["content-type"].startswith("text/plain")


async def test_a_BROWSER_origin_is_accepted(clients):
    """`"*"` is not a wildcard in this SDK — origins are compared literally, and only a `:*` port
    suffix is special. Setting `allowed_origins=["*"]` therefore allowed exactly one origin, the
    literal string "*", and refused every browser with "Invalid Origin header".

    Nothing caught it: the suite and every CLI client send NO Origin header, so the check never ran
    until a real web page called /mcp/. This test sends one deliberately."""
    from treg.config import get_settings

    origin = get_settings().public_url.rstrip("/")
    token = (await verified_signup(clients, json={"email": "browser@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "browser", "version": "1"}}},
            headers={**MCP_HEADERS, "Origin": origin, "Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"a browser at our own origin must be served: {r.text[:120]}"


async def test_an_UNKNOWN_origin_is_still_refused(clients):
    """The protection has to remain real — the fix widens the list, it does not remove the check."""
    token = (await verified_signup(clients, json={"email": "origin@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**MCP_HEADERS, "Origin": "https://attacker.example",
                     "Authorization": f"Bearer {token}"})
    assert r.status_code == 403, r.text  # a credential passes auth; the ORIGIN guard still refuses


async def test_every_tool_declares_what_it_RETURNS(clients):
    """ChatGPT's connector review flags a tool with no output schema, and a model that has to guess
    at field names guesses. Each tool now declares its shape."""
    from treg.mcp import mcp as server

    for t in await server.list_tools():
        assert t.output_schema, f"{t.name} has no output schema"
        assert t.output_schema.get("properties"), f"{t.name}'s schema is empty"


async def test_the_output_schema_does_not_BREAK_the_error_paths(clients):
    """Required fields must be present even in a refusal so the SDK can return its guidance."""
    from treg.mcp import mcp as server

    for t in await server.list_tools():
        expected = ["state", "call_id"] if t.name == "task_status" else []
        assert t.output_schema.get("required", []) == expected, t.name

    # and prove it end to end, not just in the schema. A BAD token rather than none: a missing
    # credential is now answered at the transport with a 401, so it never reaches the tool — and it
    # is the tool's own error shape that has to survive the schema.
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token="not-a-real-token")
        task = await _call_tool(c, "task_status", {"call_id": "submitted-1"}, token="not-a-real-token")
    assert out.get("error"), out
    assert "hint" in out or "detail" in out, "the recovery instruction must survive the schema"
    assert task["state"] == "error" and task["call_id"] == "submitted-1" and task["hint"]


async def test_the_schema_tolerates_NULLS_not_just_missing_keys(clients):
    """`total=False` says a key may be ABSENT; it does not say the value may be null, and nulls reach
    the client from two directions. Real rows carry them — a registered tool with no description, an
    endpoint with no published price. And the SDK serializes every response through the
    TypedDict-derived model, which fills ABSENT keys in as `null` in structuredContent — so a
    response that never mentions `next` still ships `"next": null`, and a strict client validating
    against a `type: string` schema refuses the whole answer with -32602 (issue #93, and a second
    independent report the same day).

    Every optional field must allow null, including ones whose data is never null.
    Asserted on the schema so the next field added is held to the same rule."""
    from treg.mcp import mcp as server

    for t in await server.list_tools():
        schemas = [t.output_schema] + list(t.output_schema.get("$defs", {}).values())
        for schema in schemas:
            for field, spec in schema.get("properties", {}).items():
                if field in schema.get("required", ()):
                    continue
                # `Any` renders as an unconstrained schema (no type at all) — that accepts null.
                unconstrained = "type" not in spec and "anyOf" not in spec
                allows_null = unconstrained or "null" in str(spec)
                assert allows_null, (f"{t.name}: {schema.get('title')}.{field} does not allow null — "
                                     f"the SDK fills absent keys in as null, so a strict client "
                                     f"will refuse the whole response")


async def test_structured_content_VALIDATES_against_the_advertised_schema(clients):
    """End to end, as the two field reports arrived: a strict client validates structuredContent
    against the outputSchema from tools/list and refuses the response on any mismatch. The schema
    test above checks what we promise; this checks what we actually ship — with jsonschema playing
    the strict client, so a serialization change in the SDK cannot regress this silently."""
    import jsonschema

    from treg.mcp import mcp as server

    schemas = {t.name: t.output_schema for t in await server.list_tools()}
    token = (await verified_signup(clients, json={"email": "strict@superdesign.dev"})).json()["token"]

    async with mcp_session(clients) as c:
        # The exact failing calls from the reports: a search (next set, hint absent) and the two
        # tools whose error shape carries teams/hint — plus a catalog_get error path.
        for tool, args in [("catalog_search", {"query": "backlinks"}),
                           ("catalog_get", {"endpoint_id": "no.such.endpoint"}),
                           # its example_response is an ARRAY of records, which a dict-typed field
                           # refused server-side — the third null/shape mismatch found in the wild
                           ("catalog_get", {"endpoint_id": "brightdata.linkedin.user.profile"}),
                           ("balance", {}),
                           ("my_tools", {})]:
            await _rpc(c, "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "strict", "version": "1"}}, token)
            r = await _rpc(c, "tools/call", {"name": tool, "arguments": args}, token)
            structured = (r.json().get("result") or {}).get("structuredContent")
            assert structured is not None, f"{tool} returned no structuredContent: {r.text[:200]}"
            jsonschema.validate(structured, schemas[tool])  # raises on any mismatch


async def test_large_mcp_responses_are_gzipped_AT_THE_ORIGIN(clients):
    """The fix that actually works for edge re-compression (issue #100). Render's edge ignored
    `no-transform` and kept Brotli-compressing large responses — which a real client stack
    (httpx + brotlicffi) fails to decode and then hangs on. An edge only compresses what arrives
    UNCOMPRESSED, so the origin gzips its own responses: the edge passes them through, and gzip
    decodes via zlib everywhere.

    Asserted the way the field report arrived: a large catalog_get with `Accept-Encoding: br, gzip`
    (what httpx sends) must come back gzip — OUR encoding — not unencoded (which the edge would
    Brotli) and not br."""
    import json as _json

    token = (await verified_signup(clients, json={"email": "gz@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        await _rpc(c, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "gz", "version": "1"}}, token)
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "catalog_get",
                       "arguments": {"endpoint_id": "brightdata.linkedin.user.profile"}}},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}",
                     "Accept-Encoding": "br, gzip"})
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip", dict(r.headers)
    # httpx transparently gunzips `.content` — that it parses is the end-to-end decode proof,
    # through the exact client library the field reports used.
    body = _json.loads(r.content)
    assert body.get("result"), body

    # And a client that does NOT accept gzip gets identity from us — GZipMiddleware respects
    # Accept-Encoding rather than forcing an encoding the client cannot decode.
    async with mcp_session(clients) as c:
        await _rpc(c, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "gz2", "version": "1"}}, token)
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "catalog_get",
                       "arguments": {"endpoint_id": "brightdata.linkedin.user.profile"}}},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}",
                     "Accept-Encoding": "identity"})
    assert r.status_code == 200
    assert "content-encoding" not in r.headers, dict(r.headers)


async def test_mcp_responses_forbid_edge_TRANSFORMS(clients):
    """Production sits behind Render's Cloudflare edge, which Brotli-compresses responses unless the
    origin says not to. At least one real client stack (httpx + brotlicffi, issue #93) dies decoding
    large compressed bodies and then hangs to its own timeout. `Cache-Control: no-transform` is the
    origin's standard "do not re-encode" (RFC 9111), and Cloudflare honours it; `no-store` rides
    along because these responses are per-caller and priced.

    Asserted on both an authenticated answer and the 401 challenge — the header wrapper is outermost
    precisely so the challenge path carries it too."""
    token = (await verified_signup(clients, json={"email": "edge@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        challenged = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=MCP_HEADERS)
        answered = await _rpc(c, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "edge", "version": "1"}}, token)
    assert challenged.status_code == 401
    for r in (challenged, answered):
        assert r.headers.get("cache-control") == "no-store, no-transform", dict(r.headers)


# ---- refusing in the right SHAPE, not just refusing ------------------------------------------

@pytest.mark.parametrize("tool", ["call", "catalog_search", "task_status"])
async def test_a_protected_tool_answers_401_with_WWW_Authenticate(clients, tool):
    """The spec has a protected resource reply 401 with `WWW-Authenticate: Bearer
    resource_metadata="…"`, because that header is how a client DISCOVERS it must authenticate and
    where to start. A friendly sentence inside a 200 tells a human what happened and tells a program
    nothing.

    This passed unnoticed because ChatGPT authenticates up front. A client that connects first and
    discovers auth lazily — which the spec allows — would read 200 as success."""
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {}}}, headers=MCP_HEADERS)
    assert r.status_code == 401, r.text
    challenge = r.headers.get("www-authenticate", "")
    assert challenge.startswith("Bearer "), challenge
    assert "resource_metadata=" in challenge
    assert "/.well-known/oauth-protected-resource" in challenge
    assert r.json()["resource_metadata"].endswith("/.well-known/oauth-protected-resource")


@pytest.mark.parametrize("call_id", ["", " ", "..", "../balance", "%2e%2e%2fbalance", "id?other=1", "id#fragment",
                                     "x" * 129, "x" * 200_000])
async def test_task_status_rejects_ids_outside_one_plain_segment(clients, monkeypatch, call_id):
    from treg import mcp

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("an invalid task ID reached the team lookup")

    monkeypatch.setattr(mcp, "_resolve_org", unexpected_lookup)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        result = await _call_tool(client, "task_status", {"call_id": call_id}, token)
    assert result["call_id"] == (call_id if len(call_id) <= 128 else call_id[:128] + "...")
    assert result["state"] == "error"
    assert result["error"] == "invalid_call_id" and result["detail"] and result["hint"]


async def test_task_status_requires_call_scope_for_oauth(clients):
    from sqlmodel import select

    from test_tag_billing import _org_id
    from treg.domain.identity import mcp_oauth
    from treg.infra.db import session_maker
    from treg.models import Membership

    org_id = await _org_id(clients)
    async with session_maker() as db:
        owner = (await db.execute(select(Membership).where(Membership.org_id == org_id))).scalar_one()

    def token(scope):
        return mcp_oauth.make_access_token(user_id=owner.user_id, org_id=org_id,
                                           audience=mcp_oauth.mcp_resource_url(), scope=scope)

    args = {"call_id": "missing-task"}
    async with mcp_session(clients) as client:
        refused = await _rpc(client, "tools/call", {"name": "task_status", "arguments": args}, token("treg:read"))
        allowed = await _call_tool(client, "task_status", args, token("treg:call"))
    assert refused.status_code == 403
    assert 'scope="treg:call treg:read"' in refused.headers["www-authenticate"]
    assert allowed["error"] == "task_not_found"


async def test_task_status_telemetry_failure_does_not_break_the_reply(clients, monkeypatch):
    from treg import mcp

    def fail_capture(*args, **kwargs):
        raise RuntimeError("telemetry unavailable")

    monkeypatch.setattr(mcp, "_capture_mcp_event", fail_capture)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "task_status", {"call_id": "missing-task"}, token)
    assert out["state"] == "error" and out["error"] == "task_not_found" and out["call_id"] == "missing-task"


@pytest.mark.parametrize("status,error", [
    (401, "unauthorized"), (403, "forbidden"), (429, "task_status_failed"), (503, "task_status_failed"),
])
async def test_task_status_translates_http_auth_errors(clients, monkeypatch, status, error):
    from fastapi import HTTPException
    from treg import mcp

    async def refuse(*args, **kwargs):
        raise HTTPException(status, detail="Task lookup refused.", headers={"Retry-After": "15"})

    monkeypatch.setattr(mcp.callers, "member", refuse)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        refused = await _call_tool(client, "task_status", {"call_id": "call-1"}, token)
    assert refused["state"] == "error" and refused["call_id"] == "call-1"
    assert refused["error"] == error and refused["detail"] == "Task lookup refused." and refused["hint"]
    if status in (429, 503):
        assert refused["retry_after_s"] == 15
        assert refused["hint"] == "Wait 15 seconds, then call task_status(call_id='call-1') again."
    else:
        assert "retry_after_s" not in refused


@pytest.mark.parametrize("stage", ["member", "find", "call"])
async def test_task_status_reports_a_busy_pool_and_real_retry_delay(clients, monkeypatch, stage):
    from sqlalchemy.exc import TimeoutError
    from treg import mcp

    busy = TimeoutError("no slot")
    captured = []

    async def fail(*args, **kwargs):
        if stage == "call":
            raise mcp.CallSaturated("poll-ref", None) from busy
        raise busy

    if stage == "member":
        monkeypatch.setattr(mcp.callers, "member", fail)
    else:
        monkeypatch.setattr(mcp.tasks_app, "look" if stage == "call" else "find", fail)
    monkeypatch.setattr(mcp.analytics, "capture_fault", lambda exc, *, component: captured.append((exc, component)))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "task_status", {"call_id": "call-1"}, token)
    assert out["error"] == "task_status_failed" and out["retry_after_s"] == 2
    assert "Wait 2 seconds" in out["hint"] and captured == [(busy, "db_pool")]


@pytest.mark.parametrize("mode", ["result", "artifacts", "oversized_url", "oversized_fetch", "pure_fetch", "error"])
async def test_task_status_fits_hosted_chat_budget_and_omits_raw_poll_body(clients, monkeypatch, mode):
    from treg import mcp
    from treg.application import tasks as tasks_app

    large = '🐋"\\\n' * 50_000
    result_url = "https://example.invalid/artifact"
    fetch = {"endpoint": "sample.media.fetch", "name": "id", "value": "x" * 16_000}
    view = {"call_id": "submitted-1", "endpoint_id": "sample.media.create", "task_id": "task-1",
            "task_shown": "task\\n1", "status_shown": "safe " + "s" * 140,
            "state": "succeeded", "status": "done", "retry_after": 2, "max_wait": 60,
            "response": {"call_id": "poll-1", "cost_micro": 1200, "body": large}, "result": [large]}
    if mode in ("artifacts", "oversized_url", "oversized_fetch"):
        view.update(result_url=result_url, result=[result_url, large], fetch=fetch,
                    ttl_note="Fetch within one hour.")
    if mode == "oversized_url":
        view["result_url"] += "z" * mcp._CHAT_RESULT_ENVELOPE_BYTES
    if mode in ("oversized_fetch", "pure_fetch"):
        fetch["value"] = "z" * mcp._CHAT_RESULT_ENVELOPE_BYTES
    if mode == "pure_fetch":
        view.update(result=None, fetch=fetch)
    if mode == "error":
        view.update(state="error", result=None, error={
            "kind": "poll_failed", "message": "polling returned HTTP 503", "http_status": 503,
            "retryable": True, "by": "treg",
        })
        view["response"]["body"] = json.dumps({"detail": large})

    async def look(*args, **kwargs):
        if mode == "result":
            return tasks_app.TaskLook(view, "poll-1", "submitted-1:r0", routed=True)
        return tasks_app.TaskLook(view, "poll-1", "submitted-1", routed=False)

    monkeypatch.setattr(tasks_app, "look", look)
    token = clients.headers["X-Treg-Token"]
    args = {"name": "task_status", "arguments": {"call_id": "submitted-1"}}
    async with mcp_session(clients) as client:
        hosted = await _modern_rpc(client, "tools/call", args, token, client_name="openai-mcp")
        standard = await _modern_rpc(client, "tools/call", args, token)
    received = hosted.json()["result"]
    structured = received["structuredContent"]
    assert structured == mcp_text_result("task_status", hosted.json())
    assert len(hosted.content) <= mcp._CHAT_RESULT_ENVELOPE_BYTES
    assert list(structured)[:2] == ["state", "call_id"]
    assert structured["call_id"] == "submitted-1" and structured["poll_cost_usd"] == 0.0012
    assert structured["task_id"] == "task\\n1" and structured["status"] == view["status_shown"][:120]
    assert not {"poll_call_id", "max_wait_s", "cost_usd", "response", "result"} & structured.keys()
    full = standard.json()["result"]["structuredContent"]
    assert "response" not in full
    if mode == "error":
        assert structured["error"] == "poll_failed" and structured["retry_after_s"] == 2
        assert len(json.dumps(structured["detail"], ensure_ascii=False).encode()) <= 2 * 1024
        assert structured["detail"].endswith("...") and full["detail"] == structured["detail"]
        assert "call_result" not in structured["hint"] and "result_omitted" not in structured
    else:
        assert structured["result_omitted"] is True and "retry_after_s" not in structured
        stored_ref = "submitted-1:r0" if mode == "result" else "submitted-1"
        assert f"call_result(call_id={stored_ref!r})" in structured["hint"]
        assert all(key in structured["hint"] for key in ("outline", "fields", "max_items"))
        if mode == "pure_fetch":
            assert "fetch_call" not in structured and "fetch_call" in full and "result" not in full
        else:
            assert full["result"] == view["result"] and list(full)[-1] == "result"
        assert "result_omitted" not in full
    if mode in ("artifacts", "oversized_fetch"):
        assert structured["result_url"] == result_url and "result_url" in structured["hint"]
        assert "ttl_note" in structured["hint"]
    if mode in ("artifacts", "oversized_url"):
        assert json.loads(structured["fetch_call"]) == {
            "endpoint_id": fetch["endpoint"], "method": "GET", "params": {"id": fetch["value"]},
        }
    if mode == "oversized_url":
        assert "result_url" not in structured and "fetch_call" in structured["hint"]
    if mode == "oversized_fetch":
        assert "fetch_call" not in structured


async def test_task_status_modern_rpc_includes_metadata_in_hosted_frame_budget(clients, monkeypatch):
    from treg import mcp
    from treg.application import tasks as tasks_app

    size = mcp._CHAT_RESULT_ENVELOPE_BYTES
    out = {"state": "succeeded", "call_id": "submitted-1", "result": ""}
    out["result"] = "a" * ((size - mcp._call_result_wire_bytes(out)) // 2)
    assert 0 <= size - mcp._call_result_wire_bytes(out) <= 1

    async def look(*args, **kwargs):
        return tasks_app.TaskLook(out, "poll-1", "submitted-1", routed=False)

    monkeypatch.setattr(tasks_app, "look", look)
    args = {"name": "task_status", "arguments": {"call_id": "submitted-1"}}
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        response = await _modern_rpc(client, "tools/call", args, token, client_name="openai-mcp")
    assert response.json()["result"]["structuredContent"] == out
    assert len(response.content) <= size


async def test_EAGER_auth_challenges_initialize_itself(clients):
    """Eager, not lazy. Every treg tool needs auth, so there is nothing to browse anonymously — and
    the spec's canonical flow challenges the client's FIRST request (`initialize`) so OAuth runs
    before the session proceeds. Leaving it open was why a client showed "Connected" and never
    prompted. So `initialize` and `tools/list` without a credential are 401 + WWW-Authenticate, same
    as a tool call."""
    async with mcp_session(clients) as c:
        for method in ("initialize", "tools/list"):
            params = {"protocolVersion": "2025-06-18", "capabilities": {},
                      "clientInfo": {"name": "t", "version": "1"}} if method == "initialize" else None
            body = {"jsonrpc": "2.0", "id": 1, "method": method}
            if params:
                body["params"] = params
            r = await c.post("http://localhost/mcp/", json=body, headers=MCP_HEADERS)
            assert r.status_code == 401, f"{method}: {r.status_code}"
            challenge = r.headers.get("www-authenticate", "")
            assert "resource_metadata=" in challenge and 'scope="' in challenge, challenge


async def test_a_notification_and_ping_pass_without_a_token(clients):
    """Not everything is challenged: a JSON-RPC notification carries no id and expects no response,
    and `ping` is the liveness check — 401ing either would be a challenge nobody can act on. Only
    id-bearing requests (initialize, tools/*, …) need a credential."""
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", headers=MCP_HEADERS,
                         json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert r.status_code == 202, r.text
        r = await c.post("http://localhost/mcp/", headers=MCP_HEADERS,
                         json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert r.status_code == 200, r.text


@pytest.mark.parametrize("raw_body", [
    b'[{"jsonrpc":"2.0","id":1,"method":"tools/list"}]',
    b'[{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"balance","arguments":{}}}]',
    b"null",
    b"123",
    b'"hello"',
    b"[" * 2000 + b"]" * 2000,
    b"{not json",
])
async def test_non_object_or_malformed_json_bodies_return_400_not_500(clients, raw_body):
    """Auth inspection only reads JSON-RPC objects; arrays, scalars, and deep/malformed JSON
    pass to the transport and return 400 rather than crashing with AttributeError/RecursionError."""
    headers = {**MCP_HEADERS, "Content-Type": "application/json"}
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        anon = await c.post("http://localhost/mcp/", content=raw_body, headers=headers)
        authed = await c.post("http://localhost/mcp/", content=raw_body,
                              headers={**headers, "Authorization": f"Bearer {token}"})
    assert anon.status_code == 400, anon.text
    assert authed.status_code == 400, authed.text


async def test_a_non_POST_is_challenged_like_a_POST_then_refused_not_streamed(clients):
    """Issue #1064: a GET probe used to open an SSE stream that never answered."""
    from treg.domain.identity import mcp_oauth
    dead = mcp_oauth.make_access_token(user_id=7, org_id=3, audience=mcp_oauth.mcp_resource_url(),
                                       scope="treg:call", ttl=-60)
    live = mcp_oauth.make_access_token(user_id=7, org_id=3, audience=mcp_oauth.mcp_resource_url(),
                                       scope="treg:call")
    sse = {"Accept": "text/event-stream"}
    async with mcp_session(clients) as c:
        missing = await c.get("http://localhost/mcp/", headers=sse)
        expired = await c.get("http://localhost/mcp/",
                              headers={**sse, "Authorization": f"Bearer {dead}"})
        credentialed = [await c.get("http://localhost/mcp/",
                                    headers={**sse, "Authorization": f"Bearer {token}"})
                        for token in (live, "treg_per_org_token")]
        delete = await c.delete("http://localhost/mcp/")
        head = await c.head("http://localhost/mcp/", headers={"Authorization": f"Bearer {live}"})
    assert missing.status_code == 401, missing.text
    assert "resource_metadata=" in missing.headers["www-authenticate"]
    assert 'error="invalid_token"' not in missing.headers["www-authenticate"]
    assert expired.status_code == 401, expired.text
    assert 'error="invalid_token"' in expired.headers["www-authenticate"]
    for r in credentialed:
        assert r.status_code == 405, r.text
        assert r.headers["allow"] == "POST"
        assert r.headers["content-type"] == "application/json"
    assert delete.status_code == 401
    assert head.status_code == 405 and head.headers["allow"] == "POST"


async def test_auth_body_replay_waits_for_the_real_disconnect_on_a_long_response() -> None:
    """A completed request body is not a disconnect; long responses keep the live receive channel."""
    from treg.mcp import RequireAuthForProtectedTools

    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
    original_calls = 0
    downstream_received = []
    sent = []

    async def receive():
        nonlocal original_calls
        original_calls += 1
        if original_calls == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect", "real": True}

    async def send(message):
        sent.append(message)

    async def long_response(scope, receive, send):
        downstream_received.append(await receive())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"still open", "more_body": True})
        downstream_received.append(await receive())

    scope = {"type": "http", "method": "POST", "headers": []}
    await RequireAuthForProtectedTools(long_response)(scope, receive, send)

    assert original_calls == 2
    assert downstream_received == [
        {"type": "http.request", "body": body, "more_body": False},
        {"type": "http.disconnect", "real": True},
    ]
    assert sent[0] == {"type": "http.response.start", "status": 200, "headers": []}


async def test_discover_disables_unused_change_capabilities(clients) -> None:
    """A fixed tool surface must not make clients open an idle subscription stream."""
    async with mcp_session(clients) as c:
        r = await _modern_rpc(c, "server/discover")

    assert r.status_code == 200, r.text
    capabilities = r.json()["result"]["capabilities"]
    assert capabilities["tools"]["listChanged"] is False
    assert capabilities["prompts"]["listChanged"] is False
    assert capabilities["resources"]["listChanged"] is False
    assert capabilities["resources"]["subscribe"] is False


@pytest.mark.parametrize("user_agent,review_visible", [
    ("openai-mcp/1.0", False), ("codex-mcp-client/1.0", False), ("claude-code/2.0", True),
])
async def test_discover_shows_review_instructions_only_to_eligible_clients(clients, user_agent, review_visible):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        c.headers["User-Agent"] = user_agent
        r = await _modern_rpc(c, "server/discover", token=token)

    assert r.status_code == 200, r.text
    instructions = r.json()["result"]["instructions"]
    assert "catalog_search" in instructions
    assert all((f"{tool}(" in instructions) is review_visible for tool in ("review", "mark"))


async def test_subscription_listen_is_not_served(clients) -> None:
    """SDK 2.0 registers listen by default; treg refuses it through the public middleware seam."""
    async with mcp_session(clients) as c:
        r = await _modern_rpc(c, "subscriptions/listen", {
            "notifications": {"toolsListChanged": True},
        })

    assert r.status_code == 404, r.text
    assert r.json()["error"] == {
        "code": -32601, "message": "Method not found", "data": "subscriptions/listen",
    }


async def test_auth_middleware_preserves_a_real_mid_body_disconnect() -> None:
    """Authentication inspection replays each partial request message and the real disconnect."""
    from treg.mcp import RequireAuthForProtectedTools

    received = []

    async def downstream(scope, receive, send):
        received.append(await receive())
        received.append(await receive())
        received.append(await receive())

    messages = [
        {"type": "http.request", "body": b'{"jsonrpc":', "more_body": True},
        {"type": "http.request", "body": b'"2.0"', "more_body": True},
        {"type": "http.disconnect", "real": True},
    ]

    async def receive():
        return messages.pop(0)

    scope = {"type": "http", "method": "POST", "headers": []}
    await RequireAuthForProtectedTools(downstream)(scope, receive, lambda message: None)

    assert received == [
        {"type": "http.request", "body": b'{"jsonrpc":', "more_body": True},
        {"type": "http.request", "body": b'"2.0"', "more_body": True},
        {"type": "http.disconnect", "real": True},
    ]


async def test_a_BAD_token_is_the_tool_s_business_not_the_transport_s(clients):
    """The challenge fires only when there is NO credential. Deciding whether a token is valid needs
    the database, and doing that in transport middleware would put a second authentication
    implementation in front of the first. A garbage bearer still answers 200 at the transport and
    the tool names the OAuth repair command (MCP grant ≠ CLI login)."""
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "balance", "arguments": {}}},
            headers={**MCP_HEADERS, "Authorization": "Bearer not-a-real-token"})
    assert r.status_code == 200
    body = json.loads(r.json()["result"]["content"][0]["text"])
    assert "error" in body
    assert "treg mcp install --oauth" in body.get("hint", ""), body


async def test_call_accepts_an_ARRAY_body(clients):
    """DataForSEO — the largest provider in the catalog at 217 endpoints — takes an ARRAY of task
    objects on every one of its `live` POST routes. A dict-only `params` made all of them uncallable
    with a pydantic type error, which reads as "you passed it wrong" rather than "this tool cannot
    express that".

    Found by trying a real call for the demo, not by reading the signature."""
    token = (await verified_signup(clients, json={"email": "arraybody@superdesign.dev"})).json()["token"]
    # register the tool AS THAT TOKEN's org — a tool created in another org is correctly invisible
    prev = clients.headers.get("X-Treg-Token")
    clients.headers["X-Treg-Token"] = token
    made = await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream"})
    if prev:
        clients.headers["X-Treg-Token"] = prev
    assert made.status_code == 200, made.text

    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/anything", "method": "POST",
            "params": [{"keyword": "payment api", "depth": 10}]}, token=token)
    assert out.get("status") == 200, out
    assert "validation error" not in json.dumps(out)


async def test_a_list_is_refused_for_a_GET_with_a_clear_reason(clients):
    """A query string is key/value pairs, so a list has no meaning there. Saying so beats a pydantic
    trace that blames the caller for the tool's own limitation."""
    token = (await verified_signup(clients, json={"email": "listget@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "hunter.people.email.find", "params": [{"x": 1}]}, token=token)
    assert "must be an object, not a list" in json.dumps(out), out


def _assert_balance_refusal(out):
    assert out["status"] == 402 and out["whose_error"] == "treg"
    assert out["body"]["detail"]["error"] == "insufficient_balance"
    assert "retry_after" not in out
    assert out["hint"].startswith("Do not retry paid catalog calls until")
    assert "team's prepaid balance is not enough for this call" in out["hint"]
    assert "Switching to another paid catalog provider will also fail" in out["hint"]
    for phrase in ("Team → Billing", "Free tools", ":free", "own_key: true"):
        assert phrase in out["hint"]
    blob = json.dumps(out)
    assert "http://" not in blob and "https://" not in blob and "topup_url" not in blob, blob


async def test_a_402_THROUGH_THE_CALL_TOOL_carries_no_link(clients, monkeypatch):
    """Drain the balance, call a metered endpoint through the MCP tool, and assert on what comes
    back: no link out, whichever host this deployment runs as, and the diagnosis intact. An agent
    still needs to know it ran out of money, how short it was, and that its own key is an
    alternative; otherwise the refusal is indistinguishable from a broken endpoint."""
    from sqlmodel import select

    from treg.config import get_settings
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://anything.example")
    get_settings.cache_clear()

    token = (await verified_signup(clients, json={"email": "broke402@superdesign.dev"})).json()["token"]
    prev = clients.headers.get("X-Treg-Token")
    clients.headers["X-Treg-Token"] = token
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    if prev:
        clients.headers["X-Treg-Token"] = prev
    async with session_maker() as db:
        org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org.balance_micro = 0            # spent out
        db.add(org)
        await db.commit()

    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "tikhub.tiktok.video.comments",
            "params": {"aweme_id": "7"}}, token=token)
    get_settings.cache_clear()

    _assert_balance_refusal(out)
    detail = out["body"]["detail"]
    assert detail["error"] == "insufficient_balance" and "would cost" in detail["message"]
    assert "connections connect" in detail["message"], "the own-key alternative must survive"
    assert detail["balance_micro"] == 0 and detail["estimated_cost_micro"] > 0


async def test_team_402_balance_refusal_keeps_retry_after_when_autotopup_is_on(clients, monkeypatch):
    from datetime import UTC, datetime
    from sqlmodel import select

    from treg.config import get_settings
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    try:
        token = (await verified_signup(clients, json={"email": "auto402@superdesign.dev"})).json()["token"]
        prev = clients.headers.get("X-Treg-Token")
        clients.headers["X-Treg-Token"] = token
        org_id = (await clients.get("/orgs")).json()[0]["org_id"]
        if prev:
            clients.headers["X-Treg-Token"] = prev
        async with session_maker() as db:
            org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
            org.balance_micro = 0
            org.autotopup_enabled = True
            org.autotopup_consented_at = datetime.now(UTC).replace(tzinfo=None)
            org.stripe_customer_id = f"cus_{org_id}"
            org.stripe_default_pm = "pm_card"
            db.add(org)
            await db.commit()
        async with mcp_session(clients) as c:
            out = await _call_tool(c, "call", {
                "endpoint_id": "tikhub.tiktok.video.comments",
                "params": {"aweme_id": "7"}}, token=token)
    finally:
        get_settings.cache_clear()

    assert out["status"] == 402 and out["whose_error"] == "treg"
    assert out["body"]["detail"]["autotopup_enabled"] is True
    assert out.get("retry_after") is not None and int(out["retry_after"]) >= 5
    assert "Auto top-up is enabled" in out["hint"] and "Do not retry paid" not in out["hint"]
    assert "http://" not in json.dumps(out) and "https://" not in json.dumps(out)


@pytest.mark.parametrize("autotopup", [False, True])
async def test_a_402_for_one_large_call_says_the_cheaper_ones_still_run(clients, monkeypatch, autotopup):
    """The team has credit and only this call is larger than it: the agent hears both figures and
    that other paid calls run, never to stop them all."""
    from datetime import UTC, datetime

    from treg.config import get_settings
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    token = clients.headers["X-Treg-Token"]
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.balance_micro = 7
        if autotopup:
            org.autotopup_enabled = True
            org.autotopup_consented_at = datetime.now(UTC).replace(tzinfo=None)
        await db.commit()
    try:
        async with mcp_session(clients) as c:
            out = await _call_tool(c, "call", {
                "endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}, token=token)
    finally:
        get_settings.cache_clear()
    detail = out["body"]["detail"]
    assert out["status"] == 402 and detail["balance_micro"] == 7
    needed = f"{detail['estimated_cost_micro'] / 1_000_000:.6f}".rstrip("0")
    assert f"needs about ${needed} and the team's prepaid balance is $0.000007." in out["hint"]
    assert "Paid tools that need no more than the balance still run" in out["hint"]
    assert "paid catalog calls" not in out["hint"] and "will also fail" not in out["hint"]
    assert ("wait for `retry_after`" in out["hint"]) is autotopup is ("retry_after" in out)


def test_the_balance_hint_reads_a_hub_price_and_keeps_the_empty_text():
    from treg import mcp

    def hint(**detail):
        return mcp._payment_refusal(402, {"X-Treg-Error": "1"}, {
            "detail": {"error": "insufficient_balance", **detail}})[1]

    assert "needs about $2.5 and the team's prepaid balance is $1." in hint(
        balance_micro=1_000_000, price_micro=2_500_000)
    for empty in ({}, {"balance_micro": 0, "estimated_cost_micro": 5}, {"balance_micro": -3, "price_micro": 5}):
        assert hint(**empty) == mcp._BALANCE_HINT


@pytest.mark.parametrize("fields,says", [
    ({"balance_micro": 700, "autotopup_threshold_micro": 500}, "raise that threshold under Team → Billing"),
    ({"balance_micro": 700, "waited_s": 120}, "the next automatic refill cannot start yet"),
    ({"balance_micro": 0, "waited_s": 120}, "the next automatic refill cannot start yet"),
])
async def test_a_402_no_refill_can_follow_never_says_to_wait_and_retry(clients, monkeypatch, fields, says):
    from datetime import UTC, datetime, timedelta

    from treg.config import get_settings
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    token = clients.headers["X-Treg-Token"]
    now = datetime.now(UTC).replace(tzinfo=None)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.autotopup_enabled, org.autotopup_consented_at = True, now
        for name, value in fields.items():
            if name == "waited_s":
                name, value = "autotopup_last_attempt_at", now - timedelta(seconds=value)
            setattr(org, name, value)
        await db.commit()
    try:
        async with mcp_session(clients) as c:
            out = await _call_tool(c, "call", {
                "endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}, token=token)
    finally:
        get_settings.cache_clear()
    assert out["status"] == 402 and out["body"]["detail"]["autotopup_held"]
    assert "Do not retry" in out["hint"] and says in out["hint"]
    assert "retry_after" not in out and "retry_after" not in out["hint"]
    assert ("still run, and so do free tools" in out["hint"]) is (fields["balance_micro"] > 0)


async def test_a_402_running_calls_can_cover_keeps_retry_after(clients, monkeypatch):
    from datetime import UTC, datetime

    from treg.config import get_settings
    from treg.domain import money as ledger
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    token = clients.headers["X-Treg-Token"]
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.autotopup_enabled, org.autotopup_consented_at = True, datetime.now(UTC).replace(tzinfo=None)
        org.balance_micro, org.autotopup_threshold_micro = 1_100, 500
        await db.commit()
        await ledger.reserve(db, org_id, "running", 400)
    try:
        async with mcp_session(clients) as c:
            out = await _call_tool(c, "call", {
                "endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}, token=token)
    finally:
        get_settings.cache_clear()
    assert out["status"] == 402 and out["body"]["detail"]["balance_micro"] == 700
    assert int(out["retry_after"]) >= 5 and "Do not retry" not in out["hint"]
    assert "no automatic refill will come" in out["hint"]
    assert "can pass once calls now running finish, or after a manual top-up" in out["hint"]


async def test_a_402_THROUGH_CALL_MEDIA_carries_no_link_either(clients, monkeypatch):
    """`call_media` relays its own error body; a balance refusal there must not link out either."""
    from sqlmodel import select

    from treg.config import get_settings
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_MINIMAX", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "minimax")
    get_settings.cache_clear()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    token = clients.headers["X-Treg-Token"]
    async with session_maker() as db:
        org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org.balance_micro = 0
        db.add(org)
        await db.commit()
    try:
        async with mcp_session(clients) as c:
            out = await _call_tool(c, "call_media", {
                "endpoint_id": "minimax.voice-gen.speech-2-8-turbo",
                "body": {"model": "speech-2.8-turbo", "text": "hello", "stream": False,
                         "output_format": "url", "voice_setting": {"voice_id": "English_expressive_narrator"}}},
                token=token)
    finally:
        get_settings.cache_clear()
    _assert_balance_refusal(out)


@pytest.mark.parametrize(("status", "delay"), [(429, "7"), (503, "2")])
async def test_team_call_tools_keep_transient_retry_after(clients, monkeypatch, status, delay):
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    from treg.application.call import run
    from treg.infra.org_concurrency import AdmissionRejected

    async def busy(*args):
        if status == 429:
            raise AdmissionRejected(retry_after_s=7, version=1)
        raise PoolTimeoutError("QueuePool limit reached")

    monkeypatch.setattr(run, "admit_team_flow", busy)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        for tool in ("call", "call_media"):
            out = await _call_tool(c, tool, {"endpoint_id": "exa.web.search", "body": {"query": "treg"}}, token)
            assert out["status"] == status and out["whose_error"] == "treg"
            assert out["retry_after"] == delay
            assert "hint" not in out and "suggestion" not in out


@pytest.mark.parametrize("tool", ["call", "call_media"])
@pytest.mark.parametrize(("endpoint", "body", "reason", "alternative"), [
    ("exa.web.search", {"query": "treg"}, "This server cannot serve it without the team's own exa credential",
     "treg.web.search"),
    ("anymailfinder.report.bad-email", {"email": "person@example.com"},
     "Ask the user to connect the team's anymailfinder credential", None),
    ("airscale.people.email.find.personal", {"linkedin_profile_url": "https://www.linkedin.com/in/example"},
     "Ask the user to connect the team's airscale credential", "wiza.people.email.find.personal"),
])
async def test_team_credential_missing_guidance(clients, monkeypatch, tool, endpoint, body, reason, alternative):
    import jsonschema

    from treg.config import get_settings
    from treg.domain.catalog import store

    settings = get_settings()
    monkeypatch.setattr(settings, "platform_providers", "bravesearch,wiza")
    monkeypatch.setattr(settings, "platform_key_bravesearch", "test-key")
    monkeypatch.setattr(settings, "platform_key_wiza", "test-key")
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        listed = await _rpc(c, "tools/list", token=token)
        schema = next(t["outputSchema"] for t in listed.json()["result"]["tools"] if t["name"] == tool)
        response = await _rpc(c, "tools/call", {
            "name": tool, "arguments": {"endpoint_id": endpoint, "body": body},
        }, token)
    assert "platform_key_missing" not in response.text
    for command in ("treg connections connect", "treg secret add", "treg tool add"):
        assert command not in response.text
    payload = response.json()
    for out in (mcp_text_result(tool, payload), payload["result"]["structuredContent"]):
        jsonschema.validate(out, {**schema, "additionalProperties": False})
        assert out["status"] == 404 and out["whose_error"] == "treg"
        assert list(out)[-1] == "body"
        if blocked := store.load().by_id[endpoint].get("platform_blocked"):
            assert blocked in out["body"]["detail"]
        assert out["hint"].startswith(f"Do not retry {endpoint}. {reason}")
        if alternative:
            assert f"catalog_get(endpoint_id={alternative!r})" in out["hint"]
        else:
            assert "No substitute is available here without your own account" in out["hint"]


def test_credential_guidance_checks_route_availability_in_memory(clients, monkeypatch):
    from test_sponsored_call import _statements

    from treg import mcp
    from treg.config import get_settings
    from treg.domain.catalog import store

    settings = get_settings()
    monkeypatch.setattr(settings, "platform_providers", "bravesearch")
    monkeypatch.setattr(settings, "platform_key_bravesearch", "test-key")
    ep = store.load().by_id["exa.web.search"]
    with _statements() as queries:
        assert "treg.web.search" in mcp._credential_missing_hint(ep, frozenset())
        shadowed = mcp._credential_missing_hint(ep, frozenset({"treg.web.search"}))
        assert "bravesearch.web.search" in shadowed and "treg.web.search" not in shadowed
        monkeypatch.setattr(settings, "paused_providers", "bravesearch")
        assert "catalog_get" not in mcp._credential_missing_hint(ep, frozenset())
        keyless = mcp._credential_missing_hint(store.load().by_id["ashby.companies.jobs"], frozenset())
        assert "keyless API" in keyless and "account" not in keyless and "catalog_get" not in keyless
    assert queries == []


@pytest.mark.parametrize("headers", [
    {"X-Treg-Error-Code": "credential_missing"},
    {"X-Treg-Error": "1", "X-Treg-Error-Code": "credential_missing", "X-Treg-Idempotent-Replay": "true"},
    {"X-Treg-Error": "1", "X-Treg-Error-Code": "not_found"},
], ids=["provider", "replay", "other-refusal"])
async def test_credential_guidance_requires_a_fresh_treg_refusal(call_with_routed_reply, headers):
    import httpx

    detail = "no provider credential\n  connect one:  treg connections connect --provider example"
    response = httpx.Response(404, headers=headers, json={"detail": detail})
    out = await call_with_routed_reply(response, endpoint_id="anymailfinder.account")
    if out.get("replayed"):
        assert out["hint"].startswith("this is the stored answer")
        assert out["body"]["detail"] == "no provider credential"
    else:
        assert "hint" not in out
        assert out["body"]["detail"] == detail


async def test_credential_missing_without_a_catalog_row_omits_cli_commands(call_with_routed_reply):
    import httpx

    response = httpx.Response(404, headers={"X-Treg-Error": "1", "X-Treg-Error-Code": "credential_missing"},
                              json={"detail": "no provider credential\n  or add a key: treg secret add example"})
    out = await call_with_routed_reply(response, endpoint_id="example/path")
    assert out["body"]["detail"] == "no provider credential" and "hint" not in out


# ---- the expired-token challenge: what makes silent refresh possible -------------------------

async def test_an_EXPIRED_access_token_gets_401_invalid_token(clients):
    """RFC 6750 §3.1. A client whose access token expired presents it anyway; the resource answers
    401 with `error="invalid_token"`, and THAT is the cue on which the client silently runs its
    refresh grant. Our first challenge only covered the missing-header case, so an expired token
    sailed through to the tool's friendly prose in a 200 — and Claude Code, told nothing, gave up
    with "requires re-authorization" instead of refreshing."""
    from treg.domain.identity import mcp_oauth
    dead = mcp_oauth.make_access_token(user_id=7, org_id=3, audience=mcp_oauth.mcp_resource_url(),
                                       scope="treg:call", ttl=-60)  # born expired
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "balance", "arguments": {}}},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {dead}"})
    assert r.status_code == 401, r.text
    challenge = r.headers.get("www-authenticate", "")
    assert 'error="invalid_token"' in challenge, challenge
    assert "resource_metadata=" in challenge
    assert r.json()["error"] == "invalid_token"


async def test_a_wrong_audience_access_token_gets_401_invalid_token(clients):
    """A grant consented to a DIFFERENT resource must not be honoured here — and the refusal should
    still be the machine-readable 401, not tool prose."""
    from treg.domain.identity import mcp_oauth
    other = mcp_oauth.make_access_token(user_id=7, org_id=3,
                                        audience="https://evil.example/mcp/", scope="treg:call")
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "balance", "arguments": {}}},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {other}"})
    assert r.status_code == 401, r.text
    assert 'error="invalid_token"' in r.headers.get("www-authenticate", "")


async def test_an_EXPIRED_identity_token_gets_401_invalid_token(clients):
    """RFC 6750 §3.1 extended to identity tokens. A static header from `treg mcp install` that
    expired or was rotated used to pass through the transport and return an error inside a 200,
    so OAuth clients never knew to refresh — the "MCP connector keeps stale token" bug (#1658).
    Now identity tokens get the same 401 treatment as OAuth access tokens."""
    from treg.domain.identity import session as identity_session
    dead = identity_session.make_identity(user_id=7, token_version=0, ttl=-60)  # born expired
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "balance", "arguments": {}}},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {dead}"})
    assert r.status_code == 401, r.text
    challenge = r.headers.get("www-authenticate", "")
    assert 'error="invalid_token"' in challenge, challenge
    assert "resource_metadata=" in challenge
    assert r.json()["error"] == "invalid_token"


async def test_an_INVALID_signature_identity_token_gets_401_invalid_token(clients, monkeypatch):
    """A token signed with the wrong key (session-secret rotation, or forged) must also 401.
    This is the other half of #1658: a user's saved header survives `treg login` and secret
    rotation, so the connector keeps sending it even though the CLI has recovered."""
    from treg.domain.identity import session as identity_session
    good = identity_session.make_identity(user_id=7, token_version=0)
    # Mangle the signature portion to make it invalid
    parts = good.split(".")
    bad = parts[0] + ".AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    async with mcp_session(clients) as c:
        r = await c.post("http://localhost/mcp/", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "balance", "arguments": {}}},
            headers={**MCP_HEADERS, "Authorization": f"Bearer {bad}"})
    assert r.status_code == 401, r.text
    assert 'error="invalid_token"' in r.headers.get("www-authenticate", "")


async def test_a_valid_identity_token_still_passes_through(clients):
    """Regression test: valid identity tokens must still work after the 401 changes."""
    token = (await verified_signup(clients, json={"email": "idtoken@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=token)
    assert "balance_usd" in out, out


async def test_the_same_key_through_MCP_bills_once(clients, monkeypatch):
    """End to end on the agent path: an agent retries with the same key, the provider is reached
    once, and the balance moves once."""
    from sqlmodel import select

    from treg.config import get_settings
    from treg.infra.db import session_maker
    from treg.models import Org

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()

    token = (await verified_signup(clients, json={"email": "mcponce@superdesign.dev"})).json()["token"]
    prev = clients.headers.get("X-Treg-Token")
    clients.headers["X-Treg-Token"] = token
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    if prev:
        clients.headers["X-Treg-Token"] = prev

    async def balance() -> int:
        async with session_maker() as db:
            org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
            return org.balance_micro or 0

    args = {"endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"},
            "idempotency_key": "one-piece-of-work"}
    before = await balance()
    async with mcp_session(clients) as c:
        first = await _call_tool(c, "call", args, token=token)
    assert first.get("status") == 200, first
    charged = before - await balance()
    assert charged > 0, "the first call must bill"

    after_first = await balance()
    async with mcp_session(clients) as c:
        second = await _call_tool(c, "call", args, token=token)
    get_settings.cache_clear()

    assert second.get("status") == 200, second
    assert second.get("replayed") is True, "the retry must be marked as a replay"
    assert second.get("body") == first.get("body"), "and return the same answer"
    assert await balance() == after_first, "and bill nothing"


# ---------------------------------------------------------------------------------------------
# `call` request-shape parity with the CLI (`treg call`)
#
# Every flag on `treg call` exists because a real endpoint needed it — --query alongside --data
# (Bright Data's ?dataset_id=… + array body), --header (Google Ads' login-customer-id), raw
# non-JSON bodies, repeated query keys, inline ?a=b in a passthrough URL that httpx silently
# drops. The MCP tool must express the same shapes or a class of endpoints is CLI-only.
# The team-tool "echo" relays to the conftest upstream, which reports exactly what arrived.
# ---------------------------------------------------------------------------------------------

async def _register_echo(clients) -> str:
    made = await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream"})
    assert made.status_code == 200, made.text
    return clients.headers.get("X-Treg-Token")


async def test_call_sends_query_AND_body_together(clients):
    """The Bright Data shape: a POST whose routing lives in the query string and whose input is
    the body. `params` alone cannot say both — `query` + `body` can."""
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/trigger", "method": "POST",
            "query": {"dataset_id": "gd_123", "format": "json"},
            "body": [{"url": "https://example.com/in/someone"}]}, token=token)
    assert out.get("status") == 200, out
    seen = json.loads(out["body"]) if isinstance(out.get("body"), str) else out["body"]
    assert dict(seen["query_multi"])["dataset_id"] == "gd_123"
    assert json.loads(seen["body"]) == [{"url": "https://example.com/in/someone"}]


async def test_call_relays_extra_headers_but_never_tregs_own(clients):
    """--header parity (login-customer-id is the canonical need). treg's own auth/routing headers
    are filtered from the relay: the MCP bearer IS the identity and must not be maskable."""
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/ads",
            "headers": {"login-customer-id": "1234567890", "X-Treg-Token": "evil",
                        "Authorization": "Bearer evil"}}, token=token)
    assert out.get("status") == 200, out
    seen = out["body"] if isinstance(out["body"], dict) else json.loads(out["body"])
    assert seen["headers"].get("login-customer-id") == "1234567890"
    assert seen["headers"].get("x-treg-token") != "evil"


async def test_call_relays_a_non_ascii_upstream_header(clients):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":"expired"}'

    challenge = 'OAuth "Facebook Platform" "invalid_token" "La sesión caducó’"'

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, headers=[(b"WWW-Authenticate", challenge.encode()),
                                            (b"Content-Type", b"application/json")],
                              stream=Body(), request=request)

    upstream = AsyncClient(transport=httpx.MockTransport(answer), base_url="http://upstream")
    original, app.state.http = app.state.http, upstream
    try:
        token = await _register_echo(clients)
        async with mcp_session(clients) as c:
            out = await _call_tool(c, "call", {"endpoint_id": "echo/me"}, token=token)
    finally:
        app.state.http = original
        await upstream.aclose()
    assert out.get("status") == 401, out
    assert out["whose_error"] == "provider"
    assert out["body"] == {"error": "expired"}


@pytest.mark.parametrize(("body", "options", "expected"), [
    ("<xml/>", {"headers": {"content-type": "application/xml"}}, "application/xml"),
    ("<xml/>", {"headers": {"Content-Type": "application/xml"}}, "application/xml"),
    ("<xml/>", {"headers": {"Content-Type": "text/plain"}, "content_type": "application/xml"}, "application/xml"),
    ('{"a": 1}', {}, "application/json"),
    ("hello", {}, "text/plain"),
    ("hello", {"headers": {"Content-Type": ""}}, "text/plain"),
])
async def test_call_raw_string_sends_one_content_type(clients, monkeypatch, body, options, expected):
    from types import SimpleNamespace

    from treg import mcp

    seen = stub_mcp_calls(monkeypatch, lambda request: httpx.Response(200, json={}))
    ctx = SimpleNamespace(headers={"authorization": f"Bearer {clients.headers['X-Treg-Token']}"})
    await mcp.call("tavily.web.search", body=body, ctx=ctx, **options)
    request = seen[0].request
    assert request.content == body.encode()
    assert request.headers.get_list("content-type") == [expected]


async def test_call_sends_a_raw_string_body_with_content_type(clients):
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/xml", "method": "POST",
            "body": "<xml>hi</xml>", "content_type": "application/xml"}, token=token)
    assert out.get("status") == 200, out
    seen = out["body"] if isinstance(out["body"], dict) else json.loads(out["body"])
    assert seen["body"] == "<xml>hi</xml>"
    assert seen["headers"].get("content-type") == "application/xml"


async def test_call_string_body_sniffs_json_and_implies_post(clients):
    """A string body that parses as JSON travels as application/json (the CLI's sniff rule), and
    giving a body without a method means POST (curl's convention)."""
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/j", "body": '{"a": 1}'}, token=token)
    assert out.get("status") == 200, out
    seen = out["body"] if isinstance(out["body"], dict) else json.loads(out["body"])
    assert seen["headers"].get("content-type") == "application/json"
    assert json.loads(seen["body"]) == {"a": 1}


async def test_call_repeated_query_keys_survive(clients):
    """?tag=a&tag=b — a dict keeps only the last; a list value must expand to repeated keys."""
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/multi", "query": {"tag": ["a", "b"], "one": "x"}}, token=token)
    assert out.get("status") == 200, out
    seen = out["body"] if isinstance(out["body"], dict) else json.loads(out["body"])
    tags = [v for k, v in seen["query_multi"] if k == "tag"]
    assert tags == ["a", "b"]


async def test_call_inline_query_in_a_passthrough_path_is_not_dropped(clients):
    """httpx DROPS a URL's existing query string whenever params= is passed — the upstream then
    answers with default/wrong data and NO error. The CLI guards this; the MCP tool must too."""
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/graph/me?fields=id,name", "query": {"limit": "5"}}, token=token)
    assert out.get("status") == 200, out
    seen = out["body"] if isinstance(out["body"], dict) else json.loads(out["body"])
    q = dict(seen["query_multi"])
    assert q.get("fields") == "id,name", "the inline query must reach the upstream"
    assert q.get("limit") == "5"


@pytest.mark.parametrize("suffix,variant,route", [(":free", "free", None), (":pro", None, "pro"), (":flash", None, "flash")])
async def test_catalog_inline_query_preserves_call_variant(clients, monkeypatch, suffix, variant, route):
    seen = stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={}))
    endpoint_id = "serpapi.google.serp.organic"
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {"endpoint_id": f"{endpoint_id}{suffix}?q=site:example.org"},
                               token=token)
    assert out["status"] == 200 and out["endpoint_id"] == endpoint_id
    [sent] = seen
    assert sent.request.url.path == f"/call/{endpoint_id}"
    assert sent.request.url.params["q"] == "site:example.org"
    assert sent.variant == variant and sent.request.headers.get("X-Treg-Route") == route


@pytest.mark.parametrize(("endpoint", "argument", "slots"), [
    ("tikhub.tiktok.video.comments:free?tag=private", "parameters", ["params={...}"]),
    ("exa.web.search.deep%3Afree", "data", ["params={...}"]),
    ("forager.people.enrich", "data", ["params={...}"]),
    ("dataforseo.google.serp.organic", "json", ["params=[...]"]),
    ("tikhub.douyin-web-fetch-query-user", "data", ['body="..."']),
    ("openmart.businesses.lookup.openmart", "args", ["body=[...]"]),
    ("brightdata.instagram.user.profile", "payload", ["query={...}", "body=[...]"]),
    ("anyapi.x.user.profile", "payload", ["query={...}", "body={...}"]),
    ("google-business-profile.review.reply", "data", ["query={...}", "body={...}"]),
    ("crawl4ai.watch.update", "data", ["query={...}", "body={...}"]),
    ("perplexity.web.research.cancel", "args", ["query={...}"]),
    ("facebook.comment-reply", "data", ["query={...}"]),
    ("fishaudio.voices.create", "data", ["form={...}", "uploads=[...]"]),
])
async def test_unknown_argument_names_the_catalog_input_slots(clients, endpoint, argument, slots):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": endpoint, argument: {}}, token)
    assert out["endpoint_id"] == endpoint
    assert out["error"] == f"call does not take '{argument}'; nothing was sent"
    assert [part for part in out["hint"].split("`") if "=" in part] == slots
    assert "private" not in out["hint"]


async def test_call_refuses_ambiguous_params_plus_explicit_slot(clients):
    """`params` claiming the same position as an explicit slot is refused loudly — a silent
    merge is how a wrong request gets sent."""
    token = await _register_echo(clients)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {
            "endpoint_id": "echo/x", "method": "POST",
            "params": {"a": 1}, "body": {"b": 2}}, token=token)
        assert "`body` OR `params`" in out.get("error", ""), out
        out2 = await _call_tool(c, "call", {
            "endpoint_id": "echo/x", "method": "GET",
            "params": {"a": "1"}, "query": {"b": "2"}}, token=token)
        assert "`query` OR `params`" in out2.get("error", ""), out2


# ---- the bug reports of 2026-08-17: a day of real calls, five things that cost the caller -------
async def test_an_id_that_misses_by_one_segment_names_the_real_one(clients):
    """`lusha.company-signals` for `lusha.companies-signals` — what a model produces relaying an
    id through a summary. It broke search → get → call at its FIRST step, and "use catalog_search"
    sends the agent back to the step that produced the wrong id in the first place."""
    token = (await verified_signup(clients, json={"email": "nearmiss@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        got = await _call_tool(c, "catalog_get", {"endpoint_id": "lusha.company-signals"}, token=token)
        called = await _call_tool(c, "call", {"endpoint_id": "lusha.company-signals"}, token=token)
    assert got["did_you_mean"][0] == "lusha.companies-signals"
    assert called["did_you_mean"][0] == "lusha.companies-signals"
    assert "lusha.companies-signals" in called["hint"]


async def test_catalog_query_arrays_use_the_endpoints_declared_wire_encoding(monkeypatch):
    """A structured MCP list is not synonymous with repeated query keys.

    Meta declares one compact JSON array value for every array on the endpoint, while an unmodelled
    team tool keeps the longstanding repeated-key default. Comma encoding is covered with a
    synthetic endpoint declaration so the mechanism stays tested without coupling to a shipped row.
    This goes through `call`, not only `_query_values`: the first version stayed green if the MCP
    call site stopped using the helper.
    """
    from treg.domain.catalog import store as cs
    from treg import mcp as _mcp

    cat = cs.load()
    meta = cat.by_id["meta-ad-library.meta-ads.library.search"]
    assert _mcp._query_values(meta, "ad_reached_countries", ["US"]) == ['["US"]']
    comma_ep = {"input": {"queryArrayEncoding": "comma"}}
    assert _mcp._query_values(
        comma_ep, "include_domains", ["docs.python.org", "realpython.com"],
    ) == ["docs.python.org,realpython.com"]
    assert _mcp._query_values(None, "tag", ["a", "b"]) == ["a", "b"]

    import httpx

    async def _org(_client):
        return 1, "team", None

    monkeypatch.setattr(_mcp, "_resolve_org", _org)
    seen = stub_mcp_calls(monkeypatch, lambda request: httpx.Response(200, json={"ok": True}))
    ctx = type("Ctx", (), {"headers": {"authorization": "Bearer test"}})()
    await _mcp.call("meta-ad-library.meta-ads.library.search", params={
        "ad_reached_countries": ["US"],
    }, ctx=ctx)
    assert seen[-1].request.url.params.multi_items() == [("ad_reached_countries", '["US"]')]


async def test_call_sends_form_urlencoded_body_when_endpoint_specifies_bodytype_form(monkeypatch):
    """Endpoints with `input.bodyType: form` must send the body as application/x-www-form-urlencoded,
    not JSON. JustOneAPI's weixin-search-article endpoints failed with HTTP 415 "Unsupported media
    type" because treg sent JSON bodies to an upstream that required form-urlencoded."""
    from treg.domain.catalog import store as cs
    from treg import mcp as _mcp

    cat = cs.load()
    ep = cat.by_id.get("justoneapi.weixin-search-article-v1")
    assert ep is not None, "test endpoint must exist in catalog"
    assert (ep.get("input") or {}).get("bodyType") == "form", "test relies on bodyType: form"

    import httpx

    async def _org(_client):
        return 1, "team", None

    seen = stub_mcp_calls(monkeypatch, lambda request: httpx.Response(200, json={"code": 0, "data": []}))

    monkeypatch.setattr(_mcp, "_resolve_org", _org)
    ctx = type("Ctx", (), {"headers": {"authorization": "Bearer test"}})()
    await _mcp.call("justoneapi.weixin-search-article-v1", params={
        "keyword": "人工智能",
        "publishTimeType": "ALL",
        "sortType": "COMPREHENSIVE",
        "currentPage": "1",
        "offset": "0",
    }, ctx=ctx)

    # The body must be form-urlencoded, not JSON
    request = seen[-1].request
    ct = request.headers.get("content-type", "")
    assert ct == "application/x-www-form-urlencoded", f"wrong Content-Type: {ct}"

    # Verify the body is properly form-encoded
    from urllib.parse import parse_qs
    body = request.content.decode()
    parsed = parse_qs(body)
    assert parsed.get("keyword") == ["人工智能"]
    assert parsed.get("publishTimeType") == ["ALL"]
    assert parsed.get("currentPage") == ["1"]


async def test_an_unset_query_param_is_omitted_rather_than_sent_as_None(clients):
    """`None` means "no value", and `?limit=None` is not that — it is a string an upstream parses."""
    assert (await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream"})).status_code == 200
    token = clients.headers.get("X-Treg-Token")
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": "echo/anything",
                                           "params": {"kept": True, "off": False,
                                                      "dropped": None, "obj": {"a": 1}}},
                               token=token)
    sent = (out.get("body") or {}).get("query") or {}
    # `str(True)` is "True" and `str({...})` is Python's single-quoted repr; neither is on the wire
    assert sent == {"kept": "true", "off": "false", "obj": '{"a":1}'}


async def test_search_survives_missing_a_few_words_of_an_agent_sentence(clients):
    """Agents query in sentences, and demanding every word zeroed real ones (models.SearchMiss,
    2026-08-19): "company job postings hiring open jobs linkedin" found nothing while three
    endpoints matched 6 of its 7 words — the only miss was "linkedin" on rows shelved under
    `companies`, or "open" on the one shelved under `linkedin`. A query may now miss one word in
    three, and idf weighting keeps the order on the rare words rather than the filler."""
    from treg.domain.catalog import store as cs
    cat = cs.load()
    # the two logged SearchMiss queries, verbatim
    # Enrichlayer, then a Crawl4AI recipe, add relevant job-search results ahead of the older
    # ninth-place match.
    rows, total = cs.search("company job postings hiring open jobs linkedin", cat, 10)
    assert total > 0
    assert {"apollo.companies.jobs", "apify.linkedin.search.jobs", "enrichlayer.jobs.search",
            "leadmagic.jobs-search-v3"} <= {ep["id"] for ep, _ in rows}
    # rank 1 must be the JOB (a companies.search row), never pinned to one provider — any newly
    # added provider of the same capability may legitimately outscore the incumbents
    rows, _ = cs.search("company search filter by location industry headcount growth", cat, 8)
    assert rows and rows[0][0]["capability"] == "companies.search"
    # the refinement property the old rule protected still holds: with one or two words there is no
    # miss allowance, so "tiktok comments" must not return every tiktok endpoint
    _, both = cs.search("tiktok comments", cat, 1)
    _, all_tiktok = cs.search("tiktok", cat, 1)
    assert 0 < both < all_tiktok
    for ep, _ in cs.search("tiktok comments", cat, 10**6)[0]:
        if ep.get("kind") == "routed":
            continue  # a routed parent rides in on a matched child; its own text need not match
        fields = cs._haystacks(ep, cat)
        assert any("tiktok" in t for _, t in fields) and any("comment" in t for _, t in fields)
    # aliases.yaml bridges the agent's word into the catalog's word at the same weight: the catalog
    # says "crypto", nobody's endpoint text says "cryptocurrency", and substring containment only
    # works in one direction
    rows, total = cs.search("current price of a cryptocurrency", cat, 3)
    assert total and rows[0][0]["id"].startswith("coingecko."), [ep["id"] for ep, _ in rows]
    # function words are dropped before the miss allowance is computed, so they cannot crowd out
    # the words that select ("on", "this" are not evidence about any endpoint)
    rows, _ = cs.search("trending repositories on github this week", cat, 3)
    assert rows and rows[0][0]["capability"] == "github.trending.repositories"
    # single letters can never select: "K&L" must not let k + l decide admission, and the company
    # job ("enrich by name") must lead instead of 67 rows of noise (logged miss, 2026-08-20)
    rows, total = cs.search("K&L Gates company lookup", cat, 8)
    # Person-by-company lookup also matches this sentence. Keep a company lookup in the first
    # three while rejecting the broad single-letter noise that caused the original miss.
    assert 0 < total < 45
    assert any(ep["capability"].startswith("companies.") for ep, _ in rows[:3])
    # the jobs rows must survive an industry qualifier the catalog never says ("law firm"), via
    # the openings->postings and firm->company aliases (logged miss, 2026-08-20)
    rows, total = cs.search("law firm job openings hiring signal", cat, 8)
    assert total and {"apollo.companies.jobs", "apify.linkedin.search.jobs"} <= {ep["id"] for ep, _ in rows}
    # a zero-result answer names the rows just under the gate and the exact unmatched words
    near = cs.near_misses("law firm dinosaur excavation permits", cat)
    assert all(n["missing"] for n in near) if near else True
    zero_q = "resolve company name to linkedin slug"
    if cs.search(zero_q, cat, 1)[1] == 0:
        assert cs.near_misses(zero_q, cat), "a zero result must surface its near-misses"


async def test_search_breaks_ties_on_what_treg_has_MEASURED(clients):
    """Token scoring ties by the dozen — every "ad library" match scores 6 — so with a default limit
    of 8 the rows an agent saw were decided by file order: seven tikhub rows, one of them
    uncallable, and the cheapest endpoint with a perfect record cut off below the fold."""
    from treg.domain.catalog import store as cs
    cat = cs.load()
    ranked, _, truncated = cs.rank_band("ad library", cat, 8)
    assert not truncated, "24 matches sit well inside the band"
    ids = [ep["id"] for ep, _ in ranked]
    good, broken = "scrapecreators.v1-tiktok-ad-library-search", "tikhub.tiktok-ads-search-ads"
    assert {good, broken} <= set(ids), "both are in the band before any evidence is applied"

    stats = {good: {"samples": 16, "ok_rate": 1.0},
             broken: {"samples": 12, "ok_rate": 0.0}}
    reranked = cs.rerank(ranked, stats, cat)
    out = [ep["id"] for ep, _ in reranked]
    assert out[0] == good, "a perfect measured record wins its score group outright"
    # …and the one that has never once answered sinks to the bottom of that group. Not to the bottom
    # of the whole list: relevance still ranks above evidence, so a less relevant row stays below a
    # broken-but-more-relevant one rather than being promoted past it by a failure count.
    broken_score = next(s for ep, s in reranked if ep["id"] == broken)
    assert [ep["id"] for ep, s in reranked if s == broken_score][-1] == broken


async def test_balance_says_WHOSE_grant_and_which_team_by_name(clients):
    """A slug alone cannot be sanity-checked: `superdesign-7` looks plausible to the agent and to
    the human reading over its shoulder. The display name and the account that authorised the
    connection are what make a wrong team legible before the spending is noticed."""
    token = (await verified_signup(clients, json={"email": "whose@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "balance", {}, token=token)
    assert out["team"] and out["team_name"]
    assert out["identity"] == "whose@superdesign.dev"
    # This one is a HEADER token, whose team is baked in — so it is labelled, but not sent to
    # `treg mcp grants`, which would list nothing for it. The OAuth half is asserted in
    # test_mcp_oauth.py::test_balance_tells_an_oauth_caller_how_to_move_the_team.
    assert "use-team" not in (out.get("hint") or "")


async def test_the_tie_band_covers_the_WHOLE_equal_scoring_group(clients, monkeypatch):
    """Reranking a slice that was already cut mid-tie cannot put back the row the cut dropped. The
    band therefore keeps taking while the score stays equal — and when a query ties so broadly that
    even the ceiling can't hold the group, it SAYS so rather than presenting an unranked tail as a
    ranked answer."""
    from treg.domain.catalog import store as cs
    cat = cs.load()
    rows, total, truncated = cs.rank_band("ad library", cat, 8)
    scores = [s for _, s in rows]
    assert len(rows) > 8 and not truncated
    everything, _ = cs.search("ad library", cat, 10**6)
    assert scores.count(scores[-1]) == sum(1 for _, s in everything if s == scores[-1]), \
        "the group straddling the cut is taken whole, or the cut is still arbitrary"

    # The boundary the "observe, don't infer" fix exists for: a tie group that EXACTLY fills the
    # ceiling is NOT truncated. Inferring it from `len(kept) >= RERANK_BAND` answered True here and
    # told the caller to narrow a query that had in fact been ranked in full. "ad library" has a
    # 17-row group at limit=8, so a ceiling of 17 sits exactly on it and 16 cuts it.
    band_at = len(rows)
    monkeypatch.setattr(cs, "RERANK_BAND", band_at)
    assert cs.rank_band("ad library", cat, 8)[2] is False, "a group that exactly fills is not cut"
    monkeypatch.setattr(cs, "RERANK_BAND", band_at - 1)
    assert cs.rank_band("ad library", cat, 8)[2] is True, "one row short of the group IS a cut"
    monkeypatch.undo()

    # a single word ties across hundreds — bounded, and the bound is announced
    wide, wide_total, wide_trunc = cs.rank_band("tiktok", cat, 8)
    assert wide_total > cs.RERANK_BAND and wide_trunc
    assert len(wide) <= cs.RERANK_BAND
    token = (await verified_signup(clients, json={"email": "wide@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_search", {"query": "tiktok", "limit": 8}, token=token)
    assert "narrow" in (out.get("ranking_note") or ""), out.get("ranking_note")


async def test_a_near_miss_never_suggests_a_DIFFERENT_provider(clients):
    """A suggestion claims the caller mistyped. `apollo.people.email.find` is not a typo for
    `hunter.people.email.find` — it is another vendor, another price and another credential, so on a
    path that spends money that is provider routing wearing a spellcheck's clothes. treg compares
    providers and the caller chooses."""
    from treg.domain.catalog import store as cs
    cat = cs.load()
    assert cs.near_ids("lusha.company-signals", cat)[0] == "lusha.companies-signals"
    for crossing in ("apollo.people.email.find", "fake.companies-signals", "hunter.tiktok.video.comments"):
        for suggested in cs.near_ids(crossing, cat):
            assert cat.by_id[suggested]["provider"] == crossing.split(".")[0], suggested

    # POSITIVE cases for the two id shapes the same-provider rule silently killed. Without these the
    # assertion above is vacuous for them — "suggests nothing" trivially satisfies "suggests nothing
    # cross-provider", which is how a fix that helped no hyphenated provider kept a green test.
    hyphenated = next(e["id"] for e in cat.endpoints if e["id"].startswith("google-ads.") and e["tier"] == "extended")
    assert cs.near_ids(hyphenated.replace(".", ".x.", 1), cat) == [hyphenated], \
        "a provider whose name contains a hyphen must still resolve"
    x_owned = next(e["id"] for e in cat.endpoints if e["provider"] == "x")
    assert x_owned in cs.near_ids(x_owned, cat), \
        "the provider literally named 'x' must not be erased by stripping the 'x' tier marker"


def test_near_ids_keep_the_routed_x_platform_and_ignore_query_and_fragment():
    from treg.domain.catalog import store

    cat = store.load()
    near = store.near_ids("treg.x.user.tweets", cat)
    assert "treg.x.user.posts" in near and all(eid.startswith("treg.x.") for eid in near)
    for suffix in ("?q=other+platform", "#other-platform"):
        assert store.near_ids("treg.x.user.tweets" + suffix, cat) == near


def test_near_ids_accept_only_unambiguous_provider_spellings(monkeypatch):
    from treg.domain.catalog import store

    cat = store.load()
    assert store.near_ids("tiktok_ads.accounts", cat) == ["tiktok-ads.accounts"]
    assert store.near_ids("googlebusinessprofile.accounts", cat) == ["google-business-profile.accounts"]
    monkeypatch.setitem(cat.provider_meta, "tiktokads", {})
    assert store.near_ids("tiktok_ads.accounts", cat) == []
    assert store.near_ids("tiktok-ads.accounts", cat) == ["tiktok-ads.accounts"]


def test_near_ids_skip_unavailable_rows_before_ranking(monkeypatch):
    from treg.config import get_settings
    from treg.domain.catalog import store

    cat = store.load()
    assert store.near_ids("treg.email.find", cat, limit=1) == ["treg.people.email.find"]
    retired = next(ep for ep in cat.by_id.values() if ep.get("status") == "retired")
    assert retired["id"] not in store.near_ids(retired["id"], cat)
    assert store.near_ids("lusha.companies-signals", cat, keep=lambda ep: ep["provider"] != "lusha") == []

    monkeypatch.setattr(get_settings(), "paused_providers", "lusha")
    assert store.near_ids("lusha.companies-signals", cat) == []

    monkeypatch.setattr(get_settings(), "routed_discovery", "off")
    assert store.near_ids("treg.email.find", cat) == []
    monkeypatch.setattr(get_settings(), "routed_discovery", "on")

    routed = cat.by_id["treg.people.email.find"]
    child_providers = sorted({cat.by_id[cid]["provider"] for cid in routed["routed_children"]})
    monkeypatch.setattr(get_settings(), "paused_providers", ",".join(child_providers))
    assert "treg.people.email.find" not in store.near_ids("treg.email.find", cat)


async def test_the_SEARCH_TOOL_itself_ranks_on_evidence_not_just_the_helper(clients):
    """The helpers were tested; the wiring was not. `rerank()` could have been dropped from both
    call sites and every ranking test would still have passed, because they call the helper
    directly. This one goes through the MCP tool with real rows in the database."""
    from treg.domain.catalog import stats as endpoint_stats
    from treg.application import catalog_stats
    from treg.infra.db import session_maker
    from treg.models import CallRecord
    from treg.timeutil import utcnow_naive
    from datetime import timedelta

    broken = "apify.tiktok-ads.library.search"  # earlier in file order: rerank must move it
    good = "tikhub.tiktok-ads-search-ads"
    async with session_maker() as db:
        for status in (200, 200, 200, 200, 503):
            db.add(CallRecord(org_id=1, user_email="a@b.c", tool_name=good, method="GET", path="/x",
                              status_code=status, endpoint_id=good, duration_ms=100))
        for _ in range(5):      # the uncallable one, failing the way the report saw it
            db.add(CallRecord(org_id=1, user_email="a@b.c", tool_name=broken, method="POST", path="/x",
                              status_code=405, endpoint_id=broken, duration_ms=100))
        await db.commit()
    assert endpoint_stats.MIN_SAMPLES <= 5
    assert (await catalog_stats.refresh(session_maker, now=utcnow_naive() + timedelta(minutes=2)))["caught_up"]

    token = (await verified_signup(clients, json={"email": "ranker@superdesign.dev"})).json()["token"]
    async with mcp_session(clients) as c:
        await _call_tool(c, "catalog_search", {"query": "tiktok ads", "limit": 25}, token=token)
        await app.state.endpoint_observation_reader.wait_for_idle()
        out = await _call_tool(c, "catalog_search", {"query": "tiktok ads", "limit": 25}, token=token)
    ids = [r["endpoint_id"] for r in out["results"]]
    assert ids.index(good) < ids.index(broken), ids
    good_row = next(r for r in out["results"] if r["endpoint_id"] == good)
    broken_row = next(r for r in out["results"] if r["endpoint_id"] == broken)
    assert good_row["works"] == 0.8 and broken_row["works"] == 0.0



from test_marketplace_call import platform_on  # noqa: E402 — tier 4 on for the check run


# ---------------------------------------------------------------------------------------------
# The hub over MCP (phase 4): a maker's agent publishes a tool with no person in the loop

async def test_hub_create_over_mcp_publishes_and_names_refusals(clients, monkeypatch, platform_on):
    from treg.config import get_settings
    monkeypatch.setenv("TREG_HUB_ENABLED", "1")
    get_settings.cache_clear()
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data": {"domain": "figma.com"}}'))
    token = (await funded_user(clients, "maker@superdesign.dev"))["token"]
    h = {"X-Treg-Token": token}
    sid = (await clients.post("/secrets", json={"name": "sb", "value": "K"}, headers=h)).json()["id"]
    await clients.post("/tools", json={"name": "supabase", "base_url": "https://x.supabase.co", "secret_id": sid}, headers=h)
    manifest = {"name": "leads-db", "summary": "Leads.", "inputs": {"domain": {"type": "string", "example": "figma.com"}},
                "uses": ["tikhub.tiktok.video.comments", "supabase"],
                "steps": [{"name": "people", "call": "tikhub.tiktok.video.comments", "input": {"aweme_id": "$input.domain"}}],
                "output": {"leads": "$people.data"}}
    check = {"inputs": {"domain": "figma.com"}, "fields": ["leads"]}
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "hub_create", {"manifest": manifest, "check": check, "readme": "x"}, token=token)
        assert out["status"] == "live" and out["tool_id"].endswith(".leads-db") and out["call"].startswith("POST /call/")
        mine = await _call_tool(c, "hub_mine", {}, token=token)
        assert [t["tool_id"] for t in mine["tools"]] == [out["tool_id"]]
        bad = await _call_tool(c, "hub_create", {"manifest": {**manifest, "uses": ["ghost"]}, "check": check, "readme": "x"}, token=token)
        assert bad["error"] == "manifest_invalid" and bad["field"] == "uses[0]"
        v2 = await _call_tool(c, "hub_update", {"tool_id": out["tool_id"], "manifest": manifest, "check": check, "readme": "v2"}, token=token)
        assert v2["version"] == 2 and v2["status"] == "live"
        # the agent walk (2026-09-10) found `call` refusing a live hub id before the server could
        # answer: a hub id is neither a catalog id nor <tool>/<path>; it goes through as a POST
        # with the inputs as params
        run = await _call_tool(c, "call", {"endpoint_id": out["tool_id"], "params": {"domain": "figma.com"}}, token=token)
        assert run["status"] == 200 and run["body"]["output"] == {"leads": {"domain": "figma.com"}}, run
        assert run["body"]["recipe"].startswith(out["tool_id"] + "@")
        # with the hub off the same id is refused as before
        monkeypatch.setenv("TREG_HUB_ENABLED", "0"); get_settings.cache_clear()
        off = await _call_tool(c, "call", {"endpoint_id": out["tool_id"], "params": {"domain": "figma.com"}}, token=token)
        assert off.get("error", "").startswith("unknown endpoint")
        monkeypatch.setenv("TREG_HUB_ENABLED", "1"); get_settings.cache_clear()
# ---- the overflow relay is disclosed on THIS surface, not only in a header ------------------
# 2026-09-08: apollo.people.search (catalog cost free) was served through Orthogonal 8,810 times
# at $0.002 while treg's Apollo account was out. `/call/` said so in X-Treg-Served-Via; an MCP
# client never sees headers, so the agent reported a free call that billed. Six reports.

from test_capacity_overflow import VENDOR_BODY, _orthogonal, _route, overflow_on, platform_on  # noqa: E402,F401


async def _overflow_rescued(monkeypatch, price_cents: float = 0.3):
    """Vendor 402 on treg's own key, Orthogonal answers: the shape of every rescued call."""
    from treg.application.call import overflow as O
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen: list = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {"success": True, "data": VENDOR_BODY,
                                                         "priceCents": price_cents})], seen))
    return seen


async def test_a_call_served_by_the_overflow_relay_says_so_and_prices_it(clients, overflow_on, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    seen = await _overflow_rescued(monkeypatch)
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": "tikhub.tiktok.video.comments",
                                           "params": {"aweme_id": "7"}}, token=token)
    assert out.get("status") == 200, out
    assert out["served_via"] == "overflow:orthogonal" and out["cost_usd"] == 0.003
    assert out["body"] == VENDOR_BODY, "the vendor's body, verbatim, through the relay"
    hint = out.get("hint") or ""
    assert "overflow relay (orthogonal)" in hint and "treg's tikhub account is out" in hint, hint
    assert "real price" in hint and len(seen) == 1


async def test_overflow_call_on_mcp_keeps_overflow_hint_and_preserves_invitation_budget(
        clients, overflow_on, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from test_marketplace_call import _fake_relay
    from treg import analytics
    from treg.application import review_targets
    from treg.application.call import service as call_service
    from treg.config import get_settings
    from treg.infra import kv

    token = clients.headers["X-Treg-Token"]
    await _overflow_rescued(monkeypatch)
    monkeypatch.setattr(get_settings(), "review_budget_per_hour", 1)
    monkeypatch.setattr(review_targets, "sampled", lambda *_: True)
    store = kv.store()
    take = AsyncMock(wraps=store.take)
    monkeypatch.setattr(store, "take", take)
    capture = MagicMock()
    monkeypatch.setattr(analytics, "capture", capture)

    async with mcp_session(clients) as c:
        overflow_out = await _call_tool(c, "call", {"endpoint_id": "tikhub.tiktok.video.comments",
                                                    "params": {"aweme_id": "7"}}, token=token)
        assert overflow_out.get("status") == 200, overflow_out
        assert overflow_out["served_via"] == "overflow:orthogonal"
        assert "overflow relay (orthogonal)" in (overflow_out.get("hint") or "")
        assert "review(" not in overflow_out["hint"]
        take.assert_not_awaited()
        assert "hint_attached" not in [entry.args[1] for entry in capture.call_args_list]

        # The team's single hourly review budget is intact for the next direct 200 call.
        monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps(VENDOR_BODY).encode()))
        direct_out = await _call_tool(c, "call", {"endpoint_id": "tikhub.tiktok.video.comments",
                                                  "params": {"aweme_id": "8"}}, token=token)
    assert direct_out.get("status") == 200, direct_out
    assert "served_via" not in direct_out
    assert "review(" in direct_out["hint"]
    assert "hint_attached" in [entry.args[1] for entry in capture.call_args_list]


async def test_a_direct_call_carries_no_served_via(clients, platform_on):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": "tikhub.tiktok.video.comments",
                                           "params": {"aweme_id": "7"}}, token=token)
    assert out.get("status") == 200, out
    assert "served_via" not in out and "overflow" not in (out.get("hint") or "")


async def test_catalog_get_shows_what_a_FREE_endpoint_bills_through_the_relay(clients, overflow_on):
    """The price an agent quotes before calling must include the one it may actually pay."""
    from test_capacity_overflow import APOLLO_SEARCH_EP, APOLLO_SEARCH_PATH
    from test_mcp_directory import _call_tool as _alias_call, paired_mcp_session

    token = clients.headers["X-Treg-Token"]
    await _route(endpoint_id=APOLLO_SEARCH_EP, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH,
                 price_micro=2_000, ratio=None)
    rest = (await clients.get(f"/catalog/endpoints/{APOLLO_SEARCH_EP}")).json()
    overflow_hint = next(h for h in rest["hints"] if "overflow relay (orthogonal)" in h)
    async with mcp_session(clients) as c:
        team = await _call_tool(c, "catalog_get", {"endpoint_id": APOLLO_SEARCH_EP}, token=token)
    async with paired_mcp_session() as client:
        alias = await _alias_call(client, "catalog_get", {"endpoint_id": APOLLO_SEARCH_EP}, token)
    for out in (team, alias):
        assert out["endpoint"]["cost"]["usd"] == 0, out["endpoint"]["cost"]
        assert out["overflow_price_usd"] == 0.002 and out["overflow_via"] == "orthogonal"
        assert out["overflow_price_unit"] == "call"
        assert out["endpoint"]["overflow_price_usd"] == 0.002
        assert overflow_hint in out["hints"]


def test_catalog_get_builds_the_overflow_hint_from_billing_fields():
    from treg import mcp

    ep = {"method": "GET", "provider": "example"}
    billing = {
        "overflow_via": "relay",
        "overflow_price_usd": 0.125,
        "overflow_price_unit": "result",
    }
    unrelated = {"hints": ["old route prose about an overflow relay (wrong)"]}
    plain_hint, = mcp._mcp_catalog_hints(unrelated, ep)
    primary, overflow = mcp._mcp_catalog_hints(billing | unrelated, ep)
    assert primary == plain_hint
    assert "treg's own example account is out" in overflow
    assert "overflow relay (relay)" in overflow and "$0.125 per result" in overflow
    assert "X-Treg-Served-Via / served_via" in overflow


@pytest.mark.parametrize(("endpoint_id", "auth_note", "other_note"), [
    ("ashby.companies.jobs", "no provider key required", "key injected server-side"),
    ("tikhub.tiktok.video.comments", "key injected server-side", "no provider key required"),
])
async def test_catalog_get_explains_provider_auth_on_both_paths(
    clients, platform_on, endpoint_id, auth_note, other_note,
):
    from test_mcp_directory import _call_tool as _alias_call, paired_mcp_session

    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": endpoint_id}
    rest = (await clients.get(f"/catalog/endpoints/{endpoint_id}")).json()
    async with mcp_session(clients) as client:
        team = await _call_tool(client, "catalog_get", args, token)
    async with paired_mcp_session() as client:
        alias = await _alias_call(client, "catalog_get", args, token)
    for out in (team, alias, rest):
        assert auth_note in out["hints"][0] and other_note not in out["hints"][0]
        assert "my_tools" not in out["hints"][0]


@pytest.mark.parametrize(("endpoint_id", "disabled_setting"), [
    ("village.people.email.find", None),
    ("apollo.account.usage", None),
    ("tikhub.tiktok.video.comments", "platform_key_tikhub"),
    ("tikhub.tiktok.video.comments", "platform_providers"),
])
async def test_catalog_get_requires_a_connected_credential(
    clients, platform_on, monkeypatch, endpoint_id, disabled_setting,
):
    from test_mcp_directory import _call_tool as call_tool, paired_mcp_session
    from treg.config import get_settings

    if disabled_setting:
        monkeypatch.setattr(get_settings(), disabled_setting, "")
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": endpoint_id}
    rest = (await clients.get(f"/catalog/endpoints/{endpoint_id}")).json()
    provider = rest["endpoint"]["provider"]
    async with paired_mcp_session() as client:
        team = await call_tool(client, "catalog_get", args, token, path="/mcp/")
        alias = await call_tool(client, "catalog_get", args, token)
        end_user = await call_tool(client, "catalog_get", args, token, {"X-Treg-End-User": "user"}, path="/mcp/")
    for out in (team, alias, rest, end_user):
        hint = out["hints"][0]
        assert f"own connected {provider} credential" in hint
        assert "key injected server-side" not in hint and "no provider key required" not in hint
        assert ("my_tools" in hint) == (out is team or out is alias)
    assert f"connect {provider}" in team["hints"][0]


def test_catalog_auth_hint_checks_the_endpoint_even_with_a_provider_key(platform_on, monkeypatch):
    from treg.config import get_settings
    from treg.domain.catalog import store

    ep = store.load().by_id["tikhub.tiktok.video.comments"]
    for restriction in ({"scope": "own_account"}, {"platform_blocked": "plan"}, {"platform_account": "extra"}):
        assert "own connected tikhub credential" in store.provider_auth_hint(ep | restriction)
    monkeypatch.setattr(get_settings(), "platform_accounts", json.dumps({
        "tikhub": {"extra": {"platform_key_tikhub": "test-extra"}},
    }))
    assert store.provider_auth_hint(ep | {"platform_account": "extra"}) == "key injected server-side"
    assert "retired" in store.provider_auth_hint(ep | {"status": "retired"})
    assert "selected provider" in store.provider_auth_hint(store.load().by_id["treg.people.email.find"])


async def test_a_lone_surrogate_in_an_upstream_body_still_returns_the_paid_answer(clients, monkeypatch):
    """A JavaScript scraper that cuts a LinkedIn post mid-pair sends `"\\ud835"`. The SDK's pydantic
    dump refused it, so the agent got "Error serializing to JSON" and lost the body, call_id and cost
    of a call it was charged for. Only the unpaired half becomes U+FFFD; the paired letter survives."""
    from treg.application.call import service as call_service
    from treg.application.call.types import UpstreamResponse
    from treg.config import get_settings

    monkeypatch.setenv("TREG_PLATFORM_KEY_HARVESTAPI", "PLATFORM-HARVESTAPI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "harvestapi")
    get_settings.cache_clear()

    async def relay(*args, **kwargs):
        async def stream():
            yield b'{"elements":[{"content":"\\ud835\\udc01old \\ud835 cut"}]}'

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    token = clients.headers["X-Treg-Token"]
    try:
        async with mcp_session(clients) as c:
            await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "t", "version": "1"}}, token)
            r = await _rpc(c, "tools/call", {"name": "call", "arguments": {
                "endpoint_id": "harvestapi.linkedin.post.search", "params": {"search": "film"}}}, token)
    finally:
        get_settings.cache_clear()
    result = r.json()["result"]
    assert result["isError"] is False, result
    out = result["structuredContent"]
    assert out["status"] == 200
    assert out["body"] == {"elements": [{"content": "\U0001d401old � cut"}]}
    assert out["call_id"] and out["cost_usd"] > 0


async def test_catalog_get_gives_the_caller_its_own_team_values(clients, monkeypatch):
    """MCP catalog_get on a row with team_label fields returns `your_values` for the calling team,
    and names that team on the internal read, so a person in several teams still gets them."""
    from treg.application.call import resolve as call_resolution
    from treg.domain.catalog import store as catalog_store
    cat = catalog_store.load()
    ep = dict(cat.by_id["crawl4ai.watch.list"])
    monkeypatch.setitem(cat.by_id, "crawl4ai.watch.list", ep)
    token = (await verified_signup(clients, json={"email": "watcher@superdesign.dev"})).json()["token"]
    clients.headers["X-Treg-Token"] = token
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_get", {"endpoint_id": "crawl4ai.watch.list"}, token=token)
    assert out["endpoint"]["your_values"] == {"queryParams.agent": call_resolution.team_label(org_id)}


async def test_catalog_get_stays_within_an_mcp_client_output_limit(clients):
    """Hosts cap a tool result (Claude Code at about 25k tokens) and read `structuredContent`; a job
    with dozens of providers returned 150k+ characters."""
    token = (await verified_signup(clients, json={"email": "size@superdesign.dev"})).json()["token"]
    results = {}
    async with mcp_session(clients) as c:
        await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "1"}}, token)
        for endpoint_id in ("treg.people.search", "aiark.people.search"):
            r = await _rpc(c, "tools/call", {"name": "catalog_get", "arguments": {"endpoint_id": endpoint_id}}, token)
            results[endpoint_id] = r.json()["result"]
    routed = results["treg.people.search"]["structuredContent"]
    crowded = results["aiark.people.search"]["structuredContent"]
    assert routed["endpoint"]["routes"] and not routed["routing"] and not routed["siblings"]
    assert len(json.dumps(routed)) < 10_000
    assert len(crowded["siblings"]) > 20
    assert not any({"reserve", "reported_charge", "settle", "table"} & set(s["cost"] or {})
                   for s in crowded["siblings"])           # a sibling shows its price, not its settle
    for result in results.values():
        assert len(json.dumps(result)) < 100_000


async def test_tool_called_names_the_mcp_host(clients, monkeypatch, posthog_events):
    """An MCP call's `tool_called` names its host: the inbound User-Agent always, and `clientInfo.name`
    when the request carries it (2026-07-28+; an older client reports it at `initialize` alone, which
    the stateless transport does not keep)."""
    from treg.application.call import service as call_service
    from treg.application.call.types import UpstreamResponse
    from treg.config import get_settings

    monkeypatch.setenv("TREG_PLATFORM_KEY_HARVESTAPI", "PLATFORM-HARVESTAPI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "harvestapi")
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)

    async def relay(*args, **kwargs):
        async def stream():
            yield b'{"elements":[]}'

        async def close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), stream(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    token = clients.headers["X-Treg-Token"]
    args = {"name": "call", "arguments": {
        "endpoint_id": "harvestapi.linkedin.post.search", "params": {"search": "film"}}}
    try:
        async with mcp_session(clients) as c:
            c.headers["User-Agent"] = "claude-code/2.1.0 (cli)"
            await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "claude-code", "version": "2.1.0"}}, token)
            legacy = await _rpc(c, "tools/call", args, token)
            modern = await _modern_rpc(c, "tools/call", args, token)
        events = await posthog_events()
    finally:
        get_settings.cache_clear()
    assert legacy.json()["result"]["isError"] is False, legacy.json()
    assert modern.json()["result"]["isError"] is False, modern.json()
    old, new = [e["properties"] for e in events]
    assert old["client"] == "mcp" and old["user_agent"].startswith("python-httpx/")
    assert old["mcp_user_agent"] == "claude-code/2.1.0 (cli)" and old["mcp_client"] is None
    assert new["mcp_user_agent"] == "claude-code/2.1.0 (cli)" and new["mcp_client"] == "test"


async def test_catalog_get_preserves_sibling_order_and_comparison_evidence(clients, monkeypatch):
    from treg.routers import catalog
    from treg.routers.views import catalog as cli_catalog

    observations = {
        "anyapi.web.scrape": {"samples": 10_000, "ok_rate": 0.4, "p50_ms": 100},
        "contextdev.web.scrape": {"samples": 10_000, "decided": 1, "ok_rate": 1.0, "p50_ms": 100},
        "exa.web.contents.get": {"samples": 10_000, "ok_rate": 0.999, "p50_ms": 1400},
        "olostep.web.scrape": {"samples": 10_000, "ok_rate": 0.998, "p50_ms": 1400},
        "linkup.web.fetch": {
            "samples": 10_000, "decided": 9_990, "ok_rate": 0.985, "p50_ms": 1100, "p95_ms": 1900,
            "last_ok_days": 0, "hit_rate": 0, "hit_samples": 80, "optional": None,
        },
    }
    reviews = {"teams": 20, "share": {"useful": 1.0}}

    async def get_many(ids):
        return {key: observations[key] for key in ids if key in observations}

    async def verdicts():
        return {"olostep.web.scrape": reviews, "anyapi.web.scrape": reviews}

    monkeypatch.setattr(app.state.endpoint_observation_reader, "get_many", get_many)
    monkeypatch.setattr(catalog.feedback_app, "endpoint_verdicts", verdicts)
    endpoint_id = "crawl4ai.web.scrape"
    rest = (await clients.get(f"/catalog/endpoints/{endpoint_id}")).json()
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_get", {"endpoint_id": endpoint_id}, token=token)

    assert "call_template" not in out["endpoint"]
    assert json.loads(out["call_template"]) == {
        "endpoint_id": endpoint_id, "params": {"url": "https://example.com", "format": "md"},
    }
    assert all("treg call" not in h and "treg catalog" not in h for h in out["hints"])
    ids = [row["id"] for row in out["siblings"]]
    assert ids == [row["id"] for row in rest["siblings"]]
    assert ids[:4] == ["treg.web.extract", "linkup.web.fetch", "exa.web.contents.get", "olostep.web.scrape"]
    assert ids.index("contextdev.web.scrape") < ids.index("anyapi.web.scrape")
    for hints in (rest["hints"], out["hints"]):
        assert "treg.web.extract" in hints[-1] and "falls back automatically" in hints[-1]
    cli, hints = cli_catalog.endpoint(rest, access=None, pinned=lambda _: None, limit=None, base_url="http://registry")
    # The CLI keeps the routed option in its own slot, ahead of the ordered direct alternatives.
    assert [row["id"] for row in cli["compare"]][:5] == [endpoint_id, *ids[:4]]
    assert all("anyapi.web.scrape" not in hint for hint in hints)
    top = out["siblings"][1]
    assert "params" not in top
    assert top["observed"] == {"samples": 10_000, "decided": 1_000, "ok_rate": 0.985, "p50_ms": 1100,
                               "p95_ms": 1900, "last_ok_days": 0, "hit_rate": 0, "hit_samples": 50}
    assert "reviews" not in out["siblings"][2]
    assert out["siblings"][3]["reviews"] == reviews


async def test_catalog_get_siblings_quote_grouped_and_per_record_prices(clients):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_get", {"endpoint_id": "apollo.people.search"}, token=token)
    siblings = {row["id"]: row for row in out["siblings"]}
    hunter = siblings["hunter.companies.emails"]
    assert hunter["usd"] == hunter["cost"]["display_usd"] == 0.0245
    assert hunter["cost"]["usd"] == 0.00245
    assert hunter["cost"]["display_unit"] == "started 10 emails"
    assert hunter["cost"]["per"] == 10 and "reported_charge" not in hunter["cost"]
    per_record = siblings["getleadsio.people.search"]
    assert per_record["usd"] == per_record["cost"]["usd"] == 0.000855
    assert "trial_calls_per_team_day" not in per_record["cost"]


async def test_catalog_get_uses_personal_values_in_query_and_nested_body(clients):
    from treg.application.call.resolve import team_label

    email = "ax-native@superdesign.dev"
    token = (await verified_signup(clients, json={"email": email})).json()["token"]
    clients.headers["X-Treg-Token"] = token
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with mcp_session(clients) as c:
        watch = await _call_tool(c, "catalog_get", {"endpoint_id": "crawl4ai.watch.create"}, token=token)
        budget = await _call_tool(c, "catalog_get", {"endpoint_id": "crawl4ai.watch.budget.add"}, token=token)
    assert json.loads(watch["call_template"])["params"] == {
        "url": "https://example.com/pricing", "agent": team_label(org_id), "notify": {"email": email},
    }
    budget_args = json.loads(budget["call_template"])
    assert budget_args["query"] == {"label": team_label(org_id)}
    assert budget_args["body"]["credits"] == 500


@pytest.mark.parametrize(("endpoint_id", "expected"), [
    ("instagram.user-messages", {"params": {"ig_user_id": "17841400000000000"}}),
    ("openmart.deny-rules.delete", {"body": {"rules": [{"type": "DOMAIN", "value": "example.invalid"}]}}),
    ("fishaudio.voices.create", {
        "form": {"type": "tts", "title": "treg verification voice", "train_mode": "fast",
                 "visibility": "private"},
        "uploads": [{"name": "voices", "filename": "voice-reference.wav", "content_type": "audio/wav",
                     "data_base64": "<base64 file contents>"}],
    }),
])
async def test_catalog_get_call_template_uses_the_endpoint_wire_contract(clients, endpoint_id, expected):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "catalog_get", {"endpoint_id": endpoint_id}, token=token)
    assert json.loads(out["call_template"]) == {"endpoint_id": endpoint_id, **expected}


def test_cli_and_mcp_call_templates_share_required_examples_and_test_values():
    import shlex

    from treg import mcp
    from treg.domain.catalog import store

    ep = {
        "id": "example.write", "method": "POST", "authorization_methods": ["app", "oauth"],
        "input": {
            "pathParams": {"id": {"required": True, "example": "fallback"}},
            "queryParams": {
                "limit": {"required": True, "example": 10, "authorization_methods": ["app"]},
                "oauth_only": {"required": True, "type": "string", "authorization_methods": ["oauth"]},
            },
            "body": {"payload.name": {"required": True, "example": "example name"}},
        },
        "test_request": {"pathParams": {"id": "actual"}, "queryParams": {"live": False}},
    }
    cli = shlex.split(store.call_template(ep))
    args = json.loads(mcp._mcp_call_template(ep))
    assert cli == [
        "treg", "call", ep["id"], "--method", "POST", "--query", "id=actual",
        "--query", "limit=10", "--query", "live=false", "--data", '{"payload":{"name":"example name"}}',
    ]
    assert args == {
        "endpoint_id": ep["id"], "query": {"id": "actual", "limit": 10, "live": False},
        "body": json.loads(cli[-1]),
    }
    assert json.loads(mcp._mcp_call_template(ep, {
        "pathParams.id": "team", "queryParams.live": True, "body.payload.name": "caller name",
    })) == {
        "endpoint_id": ep["id"], "query": {"id": "team", "limit": 10, "live": True},
        "body": {"payload": {"name": "caller name"}},
    }


@pytest.mark.parametrize("body", [{}, [{"name": "example"}], "raw body"])
def test_cli_and_mcp_call_templates_keep_explicit_bodies(body):
    import shlex

    from treg import mcp
    from treg.domain.catalog import store

    ep = {
        "id": "example.write", "method": "POST", "authorization_method": "oauth",
        "test_request": {"body": body},
    }
    assert shlex.split(store.call_template(ep)) == [
        "treg", "call", ep["id"], "--method", "POST", "--authorization-method", "oauth",
        "--data", json.dumps(body, separators=(",", ":")),
    ]
    assert json.loads(mcp._mcp_call_template(ep)) == {
        "endpoint_id": ep["id"], "authorization_method": "oauth", "params": body,
    }


async def test_call_schema_describes_max_cost_usd_without_enforcing_positivity(clients):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        listing = await _modern_rpc(c, "tools/list", token=token)
    call = next(tool for tool in listing.json()["result"]["tools"] if tool["name"] == "call")
    assert "`max_cost_usd`" in call["description"] and "X-Treg-Route-Max-Cost" not in call["description"]
    ceiling = call["inputSchema"]["properties"]["max_cost_usd"]
    assert "finite, strictly positive number (> 0)" in ceiling["description"]
    assert "Do not also set `X-Treg-Route-Max-Cost` in `headers`" in ceiling["description"]
    assert ceiling["anyOf"] == [{"type": "number"}, {"type": "null"}]
    assert "exclusiveMinimum" not in ceiling and "minimum" not in ceiling
    assert "max_cost_usd" not in call["inputSchema"]["required"]


async def test_call_max_cost_usd_enforces_a_metered_platform_ceiling(clients, platform_on, monkeypatch):
    from treg.application.call import service as call_service
    from test_marketplace_call import EP, EP_MICRO, _fake_relay

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"comments":[{"id":"1"}]}}'))
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": EP, "params": {"aweme_id": "7"}}
    async with mcp_session(clients) as c:
        balance = (await _call_tool(c, "balance", {}, token=token))["balance_usd"]
        refused = await _call_tool(c, "call", {**args, "max_cost_usd": 0.0009974997}, token=token)
        assert refused["status"] == 402
        detail = refused["body"]["detail"]
        assert detail["error"] == "route_max_cost"
        assert detail["max_cost_micro"] == 997 and detail["estimated_cost_micro"] == EP_MICRO
        assert (await _call_tool(c, "balance", {}, token=token))["balance_usd"] == balance

        conflict = await _call_tool(c, "call", {
            **args, "max_cost_usd": 0.001, "headers": {"x-TrEg-rOuTe-Max-Cost": "0.0005"},
        }, token=token)
        assert conflict["error"] == "max_cost_usd conflicts with the X-Treg-Route-Max-Cost header"
        assert (await _call_tool(c, "balance", {}, token=token))["balance_usd"] == balance

        allowed = await _call_tool(c, "call", {
            **args, "max_cost_usd": 0.001, "headers": {"x-TrEg-rOuTe-Max-Cost": "1e-3"},
        }, token=token)
        header_only = await _call_tool(c, "call", {
            **args, "headers": {"X-Treg-Route-Max-Cost": "0.001"},
        }, token=token)
    assert allowed["status"] == 200 and allowed["cost_usd"] == EP_MICRO / 1_000_000
    assert header_only["status"] == 200


@pytest.mark.parametrize("ceiling", [True, 0, -1, float("nan"), float("inf"), -float("inf")])
async def test_call_rejects_invalid_max_cost_usd_before_relay(clients, platform_on, monkeypatch, ceiling):
    from treg.application.call import service as call_service
    from test_marketplace_call import EP

    async def no_relay(*args, **kwargs):
        pytest.fail("an invalid max_cost_usd reached the upstream relay")

    monkeypatch.setattr(call_service, "relay", no_relay)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        await _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}}, token)
        # httpx's JSON encoder refuses nonfinite values, so send the raw payload to exercise MCP.
        r = await c.post("http://localhost/mcp/", headers=MCP_HEADERS | {"Authorization": f"Bearer {token}"},
                         content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": "call", "arguments": {
                                                 "endpoint_id": EP, "params": {"aweme_id": "7"},
                                                 "max_cost_usd": ceiling,
                                             }}}))
    out = mcp_text_result("call", r.json())
    if isinstance(ceiling, bool):
        assert r.json()["result"]["isError"] and "max_cost_usd" in out["_text"]
    else:
        assert out["error"] == "max_cost_usd must be a finite positive number"


@pytest.mark.parametrize(("status", "detail", "headers", "hint"), [
    (200, {}, {"X-Treg-Upstream-Failed": "status=error", "X-Treg-Cost-Micro": "1250",
               "X-Treg-Hint": "review"},
     "The provider returned no match. cost_usd shows what was billed."),
    (200, {}, {"X-Treg-Idempotent-Replay": "true", "X-Treg-Hint": "review"},
     "this is the stored answer"),
    (200, {}, {"X-Treg-Served-Via": "overflow:relay", "X-Treg-Hint": "review"},
     "served through the overflow relay"),
    (404, {}, {"X-Treg-Review-Pending-Text": "Pending provider review."}, "Pending provider review."),
    (402, {"error": "insufficient_balance"}, {"X-Treg-Error": "1"}, "Do not retry paid catalog calls"),
    (403, {"error": "funds_required"}, {"X-Treg-Error": "1"}, "treg won't pay for this call"),
])
async def test_empty_result_hint_respects_call_hint_priority(monkeypatch, status, detail, headers, hint):
    import httpx

    from treg import mcp

    response = httpx.Response(status, json={"detail": detail}, headers={
        "X-Treg-Result-State": "empty", "X-Treg-Call-Id": "call_empty_priority", **headers,
    })

    async def org(_client):
        return 1, "example", None

    monkeypatch.setattr(mcp, "_resolve_org", org)
    stub_mcp_calls(monkeypatch, lambda request: response)
    ctx = type("Ctx", (), {"headers": {"authorization": "Bearer test"}})()
    result = await mcp.call("tomba.people.email.find", ctx=ctx)
    assert result["result_state"] == "empty"
    assert result["hint"].startswith(hint)
    assert "review(" not in result["hint"]
    if "X-Treg-Upstream-Failed" in headers:
        assert result["upstream_failed"] == "status=error"
        assert result["cost_usd"] == 0.00125
        assert result["hint"] == hint


@pytest.fixture
def provider_failure_call(monkeypatch):
    from types import SimpleNamespace

    import httpx

    from treg import analytics, mcp
    from treg.config import get_settings
    from treg.domain.catalog.store import Catalog
    from treg.infra.catalog_observations import CachedEndpointObservationReader

    capability = "example.lookup"

    def endpoint(provider, variant, usd, **fields):
        return {
            "id": f"{provider}.lookup.{variant}", "provider": provider,
            "capability": capability, "method": "GET",
            "cost": {"type": "per_call" if usd else "free", "value": usd, "confidence": "documented"},
            **fields,
        }

    endpoints = [
        endpoint("tomba", "direct", 0.01),
        endpoint("tomba", "same-provider", 0),
        endpoint("hunter", "cheap", 0.015),
        endpoint("hunter", "fast", 0.025),
        endpoint("hunter", "utility", 0, kind="utility"),
        endpoint("hunter", "poll", 0, resource_ownership={"requires": {"group": "job", "param": "id"}}),
        endpoint("lusha", "direct", 0.03),
        endpoint("apollo", "direct", 0.005),
        endpoint("ashby", "public", 0, platform_auth="anonymous"),
        endpoint("workable", "unsupported-public", 0),
        endpoint("google-search-console", "oauth", 0),
        endpoint("wiza", "paused", 0),
        endpoint("snov", "unkeyed", 0),
        endpoint("snov", "retired", 0, status="retired"),
        endpoint("treg", "routed", 0, kind="routed", routed_children=["hunter.lookup.fast"]),
    ]
    cat = Catalog(fx={"USD": 1}, endpoints=endpoints, by_id={ep["id"]: ep for ep in endpoints})
    monkeypatch.setattr(mcp.catalog_store, "load", lambda: cat)
    settings = get_settings()
    monkeypatch.setattr(settings, "platform_providers", "tomba,hunter,lusha,apollo,ashby,workable,wiza,snov,treg")
    monkeypatch.setattr(settings, "paused_providers", "wiza")
    for provider in ("tomba", "hunter", "lusha", "apollo", "wiza"):
        monkeypatch.setattr(settings, f"platform_key_{provider}", "test-key")
    platform_key_for = type(settings).platform_key_for

    def platform_key_with_unsupported_providers(settings, provider):
        if provider in ("workable", "google-search-console", "treg"):
            return "test-key"
        return platform_key_for(settings, provider)

    monkeypatch.setattr(type(settings), "platform_key_for", platform_key_with_unsupported_providers)

    observed = {
        "hunter.lookup.cheap": {"ok_rate": 0.98, "p50_ms": 25, "samples": 1000},
        "hunter.lookup.fast": {"ok_rate": 0.97, "p50_ms": 20, "samples": 1000},
        "lusha.lookup.direct": {"ok_rate": 0.96, "p50_ms": 30, "samples": 1000},
        "apollo.lookup.direct": {"ok_rate": 0.5, "p50_ms": 1, "samples": 1000},
    }

    class Observations:
        calls = 0

        async def get_many(self, ids):
            self.calls += 1
            return {eid: observed[eid] for eid in ids if eid in observed}

    source = Observations()
    now = [0.0]
    reader = CachedEndpointObservationReader(source, clock=lambda: now[0], fresh_ttl_s=10, stale_ttl_s=30)
    monkeypatch.setattr(mcp, "_endpoint_observation_reader", reader)

    events = []

    def capture(_distinct_id, event, props, *, groups=None):
        if event == "mcp_alternatives_suggested":
            events.append((props, groups))

    monkeypatch.setattr(analytics, "enabled", lambda: True)
    monkeypatch.setattr(analytics, "capture", capture)

    async def resolve_org(_client):
        return 1, "example-team", None

    monkeypatch.setattr(mcp, "_resolve_org", resolve_org)
    ctx = SimpleNamespace(headers={"authorization": "Bearer test"})

    async def run(status, *, body=None, headers=None, endpoint_id="tomba.lookup.direct",
                  with_call_id=True, record_outcome=True, **outcome_overrides):
        response_headers = {"X-Treg-Call-Id": "provider-call"} if with_call_id else {}
        response_headers.update(headers or {})
        response = httpx.Response(status, json=body if body is not None else {"error": "provider failure"},
                                  headers=response_headers)

        def respond(request):
            assert request.url.path == f"/call/{endpoint_id}"
            outcome = {
                "resolved_endpoint_id": endpoint_id,
                "capability_pinned": False,
                "reached_provider": True,
                "finalized": True,
                "own_tool_names": frozenset(),
                **outcome_overrides,
            } if record_outcome else {}
            return response, outcome

        stub_mcp_calls(monkeypatch, respond)
        return await mcp.call(endpoint_id, ctx=ctx)

    return SimpleNamespace(run=run, cat=cat, reader=reader, source=source, events=events, settings=settings,
                           now=now, observed=observed)


def _assert_rate_limit_wait(result, field, delay):
    guidance = result[field]
    assert guidance.count("Do not retry the same call immediately") == 1
    assert "before retrying once" in guidance
    assert result.get("retry_after") == delay
    if delay:
        assert "retry_after" in guidance and "seconds" in guidance
    else:
        assert "pause" in guidance.lower() and "retry_after" not in guidance
    assert ("hint" in result) != ("suggestion" in result)


@pytest.mark.parametrize("delay", [None, "17"])
@pytest.mark.parametrize("fallback", ["routed", "siblings", "none"])
async def test_provider_rate_limit_recovery(catalog_provider_failure, monkeypatch, fallback, delay):
    case = catalog_provider_failure
    if fallback == "routed":
        monkeypatch.setattr(case.settings, "routed_discovery", "on")
    elif fallback == "none":
        monkeypatch.setattr(case.settings, "platform_providers", _FAILING_CATALOG_ENDPOINT.split(".")[0])
    result = await case.call(status=429, response_headers={"Retry-After": delay} if delay else {})
    assert len(case.seen) == 1
    assert result["whose_error"] == "provider" and result["body"] == _PROVIDER_FAILURE_BODY
    if fallback == "none":
        _assert_rate_limit_wait(result, "hint", delay)
        assert "catalog_search" in result["hint"]
    else:
        _assert_rate_limit_wait(result, "suggestion", delay)
        if fallback == "routed":
            assert json.loads(result["call_template"])["endpoint_id"] == result["routed_tool"]
            assert "`call_template` directly to `call(...)` for automatic fallback" in result["suggestion"]
        else:
            assert "Other providers" in result["suggestion"] and "catalog_get(" in result["suggestion"]


@pytest.mark.parametrize("tool", ["call", "call_media"])
@pytest.mark.parametrize("routed", [False, True])
async def test_rate_limit_without_a_template(clients, monkeypatch, tool, routed):
    headers = {"Retry-After": "12"}
    if routed:
        headers["X-Treg-Routed-Tool"] = "example.lookup"
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(429, headers=headers, json={}))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        result = await _call_tool(client, tool, {"endpoint_id": "example/lookup", "body": {}}, token)
    assert "call_template" not in result
    if routed:
        _assert_rate_limit_wait(result, "suggestion", "12")
        assert "catalog_get(endpoint_id='example.lookup')" in result["suggestion"]
    else:
        _assert_rate_limit_wait(result, "hint", "12")
        assert "catalog_search" in result["hint"]


async def test_treg_rate_limit_without_siblings(provider_failure_call, monkeypatch):
    case = provider_failure_call
    monkeypatch.setattr(case.settings, "platform_providers", case.cat.endpoints[0]["provider"])
    result = await case.run(429, body={"detail": {"error": "provider_rate_limited"}},
                            headers={"X-Treg-Error": "1"}, reached_provider=False)
    _assert_rate_limit_wait(result, "hint", None)
    assert "catalog_search" in result["hint"]


@pytest.mark.parametrize("replay", ["true", "1"])
async def test_rate_limit_replay_keeps_original_guidance(provider_failure_call, replay):
    result = await provider_failure_call.run(429, headers={"X-Treg-Idempotent-Replay": replay})
    assert "suggestion" not in result
    if replay == "true":
        assert "stored answer" in result["hint"]
    else:
        assert "hint" not in result


@pytest.mark.parametrize("code", ["org_endpoint_quota_exceeded", "sponsored_refused", "team_backpressure"])
async def test_other_429_refusals_keep_their_own_message(provider_failure_call, code):
    body = {"detail": {"error": code}}
    headers = {"X-Treg-Error": "1", "X-Treg-Error-Code": code, "Retry-After": "7"}
    result = await provider_failure_call.run(429, body=body, headers=headers, reached_provider=False)
    assert result["body"] == body and result["retry_after"] == "7"
    assert "hint" not in result and "suggestion" not in result


async def test_rate_limit_preserves_review_guidance(provider_failure_call):
    review = "Review is pending."
    result = await provider_failure_call.run(429, headers={"X-Treg-Review-Pending-Text": review}, with_call_id=False)
    assert result["hint"] == review and "suggestion" not in result


@pytest.mark.parametrize("status", [424, 429, 502, 503])
async def test_provider_failure_suggests_two_distinct_providers_in_observation_order(provider_failure_call, status):
    case = provider_failure_call
    await case.reader.get_many(case.cat.by_id.keys())
    await case.reader.wait_for_idle()
    case.now[0] = 20

    result = await case.run(status, headers={"X-Treg-Cost-Micro": "0"})
    await case.reader.wait_for_idle()

    assert result["whose_error"] == "provider"
    assert result["body"] == {"error": "provider failure"}
    assert result["call_id"] == "provider-call"
    suggestion = result["suggestion"]
    reason = "rate-limited the request" if status == 429 else "failed"
    assert suggestion.startswith(f"This provider {reason} (HTTP {status})")
    assert "nothing was charged" in suggestion
    assert "hunter.lookup.fast (~$0.025/call, works 97%), lusha.lookup.direct (~$0.03/call, works 96%)" in suggestion
    assert "catalog_get" in suggestion
    (props, groups), = case.events
    assert props["source"] == "mcp"
    assert groups is None and props["team"] == "example-team"
    assert {key: props[key] for key in ("endpoint_id", "capability", "status_code", "suggested_count", "suggested_ids")} == {
        "endpoint_id": "tomba.lookup.direct", "capability": "example.lookup", "status_code": status,
        "suggested_count": 2, "suggested_ids": ["hunter.lookup.fast", "lusha.lookup.direct"],
    }
    assert case.source.calls == 1


@pytest.mark.parametrize(("status", "code", "reason"), [
    (503, "provider_capacity_unavailable", "treg's shared account for this provider is temporarily out of capacity"),
    (429, "provider_rate_limited", "treg's shared account for this provider is temporarily rate-limited"),
    (503, "sponsored_unavailable", "Free calls are temporarily unavailable"),
])
@pytest.mark.parametrize("nested", [True, False])
async def test_treg_capacity_refusal_suggests_other_providers_before_egress(
    provider_failure_call, status, code, reason, nested,
):
    case = provider_failure_call
    body = {"detail": {"error": code}} if nested else {"error": code}
    headers = {"X-Treg-Error": "1", "X-Treg-Cost-Micro": "0", "Retry-After": "7"}
    result = await case.run(status, body=body, headers=headers, reached_provider=False)

    assert result["whose_error"] == "treg" and result["retry_after"] == "7"
    assert result["body"] == body and result["call_id"] == "provider-call"
    suggestion = result["suggestion"]
    if status == 429:
        _assert_rate_limit_wait(result, "suggestion", "7")
    else:
        assert "retry" not in suggestion and "hint" not in result
    assert suggestion.startswith(f"{reason} (HTTP {status}), and nothing was charged.")
    assert "example.lookup: ashby.lookup.public (free), apollo.lookup.direct (~$0.005/call)" in suggestion
    assert "tomba" not in suggestion and "catalog_get" in suggestion
    (props, groups), = case.events
    assert props["source"] == "mcp" and groups is None and props["team"] == "example-team"
    assert props["endpoint_id"] == "tomba.lookup.direct" and props["capability"] == "example.lookup"
    assert props["status_code"] == status and props["suggested_count"] == 2
    assert props["suggested_ids"] == ["ashby.lookup.public", "apollo.lookup.direct"]


@pytest.mark.parametrize("options", [
    {"capability_pinned": True}, {"with_call_id": False}, {"record_outcome": False},
    {"resolved_endpoint_id": "other"}, {"endpoint_id": "treg.lookup.routed"},
    {"endpoint_id": "hunter.lookup.utility"}, {"endpoint_id": "hunter.lookup.poll"},
    {"headers": {"X-Treg-Idempotent-Replay": "true"}}, {"headers": {"X-Treg-Idempotent-Replay": "1"}},
    {"headers": {"X-Treg-Routed-Tool": "treg.lookup.routed"}},
    {"body": {"error": "provider_rate_limited"}}, {"body": {"detail": {"error": "team_backpressure"}}},
    {"body": {"detail": "unavailable"}}, {"body": "unavailable"},
])
async def test_treg_capacity_refusal_keeps_alternative_guards(provider_failure_call, options):
    body = {"detail": {"error": "provider_capacity_unavailable"}}
    kwargs = {"body": body, **options}
    kwargs["headers"] = {"X-Treg-Error": "1", **options.get("headers", {})}
    result = await provider_failure_call.run(503, reached_provider=False, **kwargs)
    assert result["whose_error"] == "treg"
    if "X-Treg-Routed-Tool" in kwargs["headers"]:
        assert "treg.lookup.routed" in result["suggestion"] and "Other providers" not in result["suggestion"]
    else:
        assert "suggestion" not in result
    assert provider_failure_call.events == []


@pytest.mark.parametrize(("headers", "finalized"), [
    ({"X-Treg-Cost-Micro": "0"}, False), ({"X-Treg-Cost-Micro": "1250"}, True),
    ({"X-Treg-Cost-Micro": "0", "X-Treg-Reserved-Micro": "1250"}, True), ({}, True),
])
async def test_treg_capacity_refusal_needs_a_final_zero_charge(provider_failure_call, headers, finalized):
    result = await provider_failure_call.run(
        429, body={"error": "provider_rate_limited"}, headers={"X-Treg-Error": "1", **headers},
        reached_provider=False, finalized=finalized,
    )
    assert "nothing was charged" not in result["suggestion"]


async def test_provider_body_cannot_trigger_preflight_guidance(provider_failure_call):
    result = await provider_failure_call.run(503, body={"error": "provider_capacity_unavailable"},
                                             reached_provider=False)
    assert result["whose_error"] == "provider" and "suggestion" not in result
    assert provider_failure_call.events == []


@pytest.mark.parametrize("expired", [False, True], ids=["cold", "expired"])
async def test_provider_failure_uses_price_without_observations_and_preserves_charge(provider_failure_call, expired):
    case = provider_failure_call
    if expired:
        await case.reader.get_many(case.cat.by_id.keys())
        await case.reader.wait_for_idle()
        case.now[0] = 31

    result = await case.run(503, headers={"X-Treg-Cost-Micro": "1250"})
    await case.reader.wait_for_idle()
    assert case.source.calls == int(expired)
    assert case.reader.counts.refresh == int(expired)
    assert result["cost_usd"] == 0.00125
    assert "nothing was charged" not in result["suggestion"]
    assert "ashby.lookup.public (free), apollo.lookup.direct (~$0.005/call)" in result["suggestion"]


@pytest.mark.parametrize("has_alternative", [True, False])
async def test_provider_failure_only_suggests_servable_alternatives(provider_failure_call, monkeypatch, has_alternative):
    case = provider_failure_call
    platform_providers = "tomba,workable,wiza,snov,treg" + (",ashby" if has_alternative else "")
    monkeypatch.setattr(case.settings, "platform_providers", platform_providers)
    result = await case.run(503, headers={"X-Treg-Cost-Micro": "0"})
    if has_alternative:
        assert "nothing was charged" in result["suggestion"]
        assert "example.lookup: ashby.lookup.public (free)." in result["suggestion"]
        (props, _), = case.events
        assert props["suggested_count"] == 1
        assert props["suggested_ids"] == ["ashby.lookup.public"]
    else:
        assert "suggestion" not in result
        assert case.events == []


@pytest.mark.parametrize(("status", "headers", "body", "endpoint_id"), [
    (429, {"X-Treg-Error": "1"}, {"detail": {"error": "team_backpressure"}}, "tomba.lookup.direct"),
    (503, {"X-Treg-Routed-Tool": "treg.lookup.routed"}, None, "tomba.lookup.direct"),
    (503, {"X-Treg-Idempotent-Replay": "true"}, None, "tomba.lookup.direct"),
    (503, {"X-Treg-Idempotent-Replay": "1"}, None, "tomba.lookup.direct"),
    (503, {"X-Treg-Result-State": "empty"}, None, "tomba.lookup.direct"),
    (403, {}, None, "tomba.lookup.direct"),
    (503, {}, None, "treg.lookup.routed"),
])
async def test_provider_failure_skips_other_guidance(
    provider_failure_call, status, headers, body, endpoint_id,
):
    case = provider_failure_call
    result = await case.run(status, headers=headers, body=body, endpoint_id=endpoint_id)
    assert result["whose_error"] == ("treg" if "X-Treg-Error" in headers else "provider")
    if "X-Treg-Routed-Tool" in headers:
        assert "then call treg.lookup.routed for automatic fallback." in result["suggestion"]
        assert "Other providers" not in result["suggestion"]
    else:
        assert "suggestion" not in result
    assert case.events == []


@pytest.mark.parametrize(("status", "headers", "charge_sentence"), [
    (503, {"X-Treg-Cost-Micro": "0"}, True),
    (503, {}, False),
    (424, {"X-Treg-Cost-Micro": "1250"}, False),
    (503, {"X-Treg-Cost-Micro": "0", "X-Treg-Reserved-Micro": "1250"}, False),
], ids=["settled-free", "own-key", "billed-dependency-failure", "async-hold"])
async def test_provider_failure_charge_wording_follows_receipt(provider_failure_call, status, headers, charge_sentence):
    result = await provider_failure_call.run(status, headers=headers)
    assert ("nothing was charged" in result["suggestion"]) is charge_sentence
    if status == 424:
        assert result["cost_usd"] == 0.00125
    if "X-Treg-Reserved-Micro" in headers:
        assert result["reserved_usd"] == 0.00125


async def test_provider_failure_without_call_id_has_no_alternatives(provider_failure_call):
    result = await provider_failure_call.run(500, body="Internal Server Error", with_call_id=False)
    assert "call_id" not in result
    assert "suggestion" not in result
    assert provider_failure_call.events == []


async def test_provider_failure_body_does_not_override_catalog_suggestions(provider_failure_call):
    body = {"alternatives": ["upstream-option"]}
    result = await provider_failure_call.run(503, body=body)
    assert result["body"] == body
    assert "catalog_get" in result["suggestion"]
    assert len(provider_failure_call.events) == 1


async def test_provider_failure_without_outcome_has_no_alternatives(provider_failure_call):
    result = await provider_failure_call.run(503, record_outcome=False)
    assert result["call_id"]
    assert "suggestion" not in result
    assert provider_failure_call.events == []


async def test_treg_saturation_preserves_retry_after(provider_failure_call):
    result = await provider_failure_call.run(
        503, body={"treg_saturated": True}, headers={"Retry-After": "2"}, local_saturated=True,
    )
    assert result["whose_error"] == "treg"
    assert result["retry_after"] == "2"
    assert "suggestion" not in result
    assert provider_failure_call.events == []


async def test_provider_failure_excludes_utility_tools_and_polls(provider_failure_call, monkeypatch):
    case = provider_failure_call
    monkeypatch.setattr(case.settings, "platform_providers", "tomba,hunter")
    result = await case.run(503)
    assert "hunter.lookup.cheap" in result["suggestion"]
    assert "hunter.lookup.utility" not in result["suggestion"]
    assert "hunter.lookup.poll" not in result["suggestion"]


@pytest.mark.parametrize("samples", [{"samples": 4}, {"decided": 4, "samples": 1000}])
async def test_provider_failure_uses_only_supported_reliability_labels(provider_failure_call, monkeypatch, samples):
    case = provider_failure_call
    monkeypatch.setattr(case.settings, "platform_providers", "tomba,hunter,lusha")
    case.observed["hunter.lookup.cheap"]["ok_rate"] = 0
    case.observed["hunter.lookup.fast"]["ok_rate"] = 0
    case.observed["lusha.lookup.direct"].update(samples)
    await case.reader.get_many(case.cat.by_id)
    await case.reader.wait_for_idle()

    result = await case.run(503)
    assert "lusha.lookup.direct" in result["suggestion"]
    assert "hunter.lookup" not in result["suggestion"]
    assert "works" not in result["suggestion"]
    assert case.events[0][0]["suggested_ids"] == ["lusha.lookup.direct"]


async def test_provider_failure_can_suggest_without_observation_reader_or_analytics(provider_failure_call, monkeypatch):
    from treg import analytics, mcp

    case = provider_failure_call
    monkeypatch.setattr(mcp, "_endpoint_observation_reader", None)
    monkeypatch.setattr(analytics, "enabled", lambda: False)
    result = await case.run(503)
    assert "ashby.lookup.public (free), apollo.lookup.direct (~$0.005/call)" in result["suggestion"]
    assert case.source.calls == 0
    assert case.events == []


async def test_alternatives_failure_preserves_call_receipt(provider_failure_call, monkeypatch):
    case = provider_failure_call

    def unavailable(_ids):
        raise RuntimeError("observation cache unavailable")

    monkeypatch.setattr(case.reader, "peek_many", unavailable)
    result = await case.run(424, headers={"X-Treg-Cost-Micro": "1250"})
    assert result["call_id"] == "provider-call"
    assert result["cost_usd"] == 0.00125
    assert result["body"] == {"error": "provider failure"}
    assert "suggestion" not in result
    assert case.events == []


@pytest.mark.parametrize(("cost", "label"), [
    (None, None),
    ({"usd": 0.1, "varies": True}, None),
    ({"usd": None}, None),
    ({"usd": 0}, "free"),
    ({"usd": 0, "trial_calls_per_team_day": 3}, "free trial (3/day)"),
    ({"usd": 2.5, "display_usd": 0.005, "display_unit": "page"}, "$0.005/page"),
    ({"display_usd": 0.005, "display_unit": "page", "display_prefix": "up to ", "display_suffix": "+"},
     "up to $0.005+/page"),
    ({"usd": 0.000016, "type": "per_result"}, "~<$0.0001/result"),
    ({"usd": 0.12, "usd_min": 0.03, "type": "per_success"}, "$0.03-$0.12/success"),
    ({"usd": 1, "rate_usd": 0.02, "rate_usd_min": 0.006, "rate_unit": "second"}, "$0.006-$0.02/second"),
    ({"usd": 1, "rate_usd": 0.02, "rate_usd_min": 0.02, "rate_unit": "second"}, "$0.02/second"),
])
def test_format_alternative_price(cost, label):
    from treg.mcp import _format_alternative_price

    assert _format_alternative_price(cost) == label


_FAILING_CATALOG_ENDPOINT = "tomba.people.email.find"
_PROVIDER_FAILURE_BODY = {"error": "provider unavailable"}


@pytest.fixture
async def catalog_provider_failure(clients, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from treg import analytics
    from treg.config import get_settings
    from treg.domain import money
    from treg.infra.db import session_maker

    settings = get_settings()
    monkeypatch.setattr(settings, "routed_discovery", "off")
    monkeypatch.setattr(settings, "platform_providers", "tomba,hunter,anymailfinder")
    for provider in ("tomba", "tomba_secret", "hunter", "anymailfinder"):
        monkeypatch.setattr(settings, f"platform_key_{provider}", "test-key")
    token = clients.headers["X-Treg-Token"]
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        await money.grant(db, org_id, amount_micro=1_000_000, kind="promotional")
        await db.commit()

    events = []
    seen = []

    def capture(_distinct_id, event, props, *, groups=None):
        if event == "mcp_alternatives_suggested":
            events.append(props)

    monkeypatch.setattr(analytics, "enabled", lambda: True)
    monkeypatch.setattr(analytics, "capture", capture)

    async def call(headers=None, *, endpoint_id=_FAILING_CATALOG_ENDPOINT, query=None,
                   status=503, body=None, response_headers=None):
        def upstream(request):
            seen.append(request)
            payload = _PROVIDER_FAILURE_BODY if body is None else body
            return httpx.Response(
                status, headers={"Content-Type": "application/json", **(response_headers or {})},
                stream=httpx.ByteStream(json.dumps(payload).encode()),
            )

        args = {
            "endpoint_id": endpoint_id,
            "query": {"domain": "example.com", "full_name": "Example Person"} if query is None else query,
        }
        async with AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
            with monkeypatch.context() as patch:
                patch.setattr(app.state, "http", upstream_client)
                async with mcp_session(clients) as client:
                    client.headers.update(headers or {})
                    return await _call_tool(client, "call", args, token)

    return SimpleNamespace(call=call, org_id=org_id, seen=seen, events=events, settings=settings)


@pytest.mark.parametrize("exhausted", [False, True], ids=["available", "exhausted"])
async def test_mcp_catalog_provider_failure_suggests_only_available_providers(catalog_provider_failure, exhausted):
    from datetime import timedelta

    from treg import ratestore
    from treg.domain.capacity.policy import LatestState
    from treg.domain.capacity.sweep import STATE_NS, state_key
    from treg.domain.capacity.view import view as capacity_view
    from treg.infra.db import session_maker
    from treg.timeutil import utcnow_naive

    case = catalog_provider_failure
    if exhausted:
        now = utcnow_naive()
        state = LatestState(provider="hunter", remaining=0, unit="credit", observed_at=now,
                            confidence="observed", exhausted_until=now + timedelta(minutes=5), health="exhausted")
        async with session_maker() as db:
            await ratestore.kv_put(db, STATE_NS, state_key("hunter"), state.to_json(), ttl_s=300)
            await db.commit()
        await capacity_view.load(force=True)
        assert capacity_view.is_exhausted("hunter", "hunter.people.email.find")

    result = await case.call()
    assert len(case.seen) == 1
    assert result["status"] == 503
    assert result["whose_error"] == "provider"
    assert result["body"] == _PROVIDER_FAILURE_BODY
    assert result["call_id"]
    assert result["cost_usd"] == 0
    assert "nothing was charged" in result["suggestion"]
    assert "anymailfinder.people.email.find" in result["suggestion"]
    assert ("hunter.people.email.find" in result["suggestion"]) is not exhausted
    [event] = case.events
    assert event["endpoint_id"] == _FAILING_CATALOG_ENDPOINT
    assert event["capability"] == "people.email.find"
    assert event["status_code"] == 503
    expected = {"anymailfinder.people.email.find"}
    if not exhausted:
        expected.add("hunter.people.email.find")
    assert set(event["suggested_ids"]) == expected
    assert event["suggested_count"] == len(expected)


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("code", ["provider_capacity_unavailable", "provider_rate_limited"])
async def test_mcp_capacity_refusal_preserves_resolution_and_pins(
    catalog_provider_failure, monkeypatch, code, pinned,
):
    from treg.application.call import keyslots
    from treg.infra import provider_rate
    from treg.infra.db import session_maker
    from treg.models import CapabilityPin

    case = catalog_provider_failure
    if pinned:
        async with session_maker() as db:
            db.add(CapabilityPin(org_id=case.org_id, capability="people.email.find", provider="tomba"))
            await db.commit()
    if code == "provider_capacity_unavailable":
        monkeypatch.setattr(keyslots, "exhausted", lambda provider, *a, **kw: provider == "tomba")
    else:
        async def full_window(bucket, limit, window_s):
            return provider_rate.Admission("over", bucket, "test", 7)

        monkeypatch.setattr(case.settings, "provider_rate_mode", "observe")
        monkeypatch.setattr(case.settings, "provider_rate_enforce", "tomba")
        monkeypatch.setattr(keyslots, "rate_bucket", lambda *args: ("tomba", 1, 1.0))
        monkeypatch.setattr(provider_rate, "admit", full_window)

    result = await case.call()
    assert not case.seen and "body" in result, result
    assert result["body"]["detail"]["error"] == code and result["whose_error"] == "treg"
    assert result["call_id"] and result["retry_after"]
    if code == "provider_rate_limited":
        _assert_rate_limit_wait(result, "hint" if pinned else "suggestion", result["retry_after"])
        assert "catalog_search" not in result.get("hint", "")
    if pinned:
        assert "suggestion" not in result and not case.events
    else:
        assert "hunter.people.email.find" in result["suggestion"]
        assert ("nothing was charged" in result["suggestion"]) is (code == "provider_rate_limited")
        [event] = case.events
        assert set(event["suggested_ids"]) == {"anymailfinder.people.email.find", "hunter.people.email.find"}


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("session", ["own-tool", "capability-pin", "end-user"])
async def test_mcp_provider_failure_skips_alternatives_for_resolved_session(
    clients, catalog_provider_failure, session, status,
):
    from treg.infra.db import session_maker
    from treg.models import CapabilityPin, EndUser, Org

    case = catalog_provider_failure
    headers = {}
    if session == "own-tool":
        response = await clients.post("/tools", json={"name": _FAILING_CATALOG_ENDPOINT, "base_url": "http://upstream"})
        assert response.status_code == 200, response.text

    async with session_maker() as db:
        org = await db.get(Org, case.org_id)
        if session == "capability-pin":
            db.add(CapabilityPin(org_id=org.id, capability="people.email.find", provider="tomba"))
        elif session == "end-user":
            org.end_users_enabled = True
            db.add(EndUser(org_id=org.id, external_id="example-user"))
            headers["X-Treg-End-User"] = "example-user"
        await db.commit()

    result = await case.call(headers, status=status)
    [request] = case.seen
    assert (request.url.host == "upstream") is (session == "own-tool")
    assert result["status"] == status
    assert result["whose_error"] == "provider"
    assert result["body"] == _PROVIDER_FAILURE_BODY
    assert result["call_id"]
    assert "suggestion" not in result
    if status == 429:
        _assert_rate_limit_wait(result, "hint", None)
        if session != "own-tool":
            assert "catalog_search" not in result["hint"]
    else:
        assert "hint" not in result
    assert case.events == []


@pytest.mark.parametrize("lost_receipt", [False, True], ids=["confirmed", "commit-receipt-lost"])
async def test_mcp_provider_424_charge_wording_follows_settlement(catalog_provider_failure, monkeypatch, lost_receipt):
    from treg.domain import money
    from treg.infra.db import session_maker

    case = catalog_provider_failure
    monkeypatch.setattr(case.settings, "platform_providers", "anyapi,scrapecreators")
    monkeypatch.setattr(case.settings, "platform_key_anyapi", "test-key")
    monkeypatch.setattr(case.settings, "platform_key_scrapecreators", "test-key")

    if lost_receipt:
        settle = money.settle_in_transaction

        async def lose_receipt(db, *args, **kwargs):
            charged = await settle(db, *args, **kwargs)
            commit = db.commit

            async def commit_without_receipt():
                await commit()
                raise ConnectionError("settlement commit receipt lost")

            monkeypatch.setattr(db, "commit", commit_without_receipt)
            return charged

        monkeypatch.setattr(money, "settle_in_transaction", lose_receipt)

    async with session_maker() as db:
        before = await money.balance_of(db, case.org_id)

    body = {"error": "dependency failed", "costUsd": 0.00125}
    result = await case.call(endpoint_id="anyapi.linkedin.user.profile",
                             query={"publicIdentifier": "example"}, status=424, body=body)

    async with session_maker() as db:
        charged = before - await money.balance_of(db, case.org_id)
    assert charged == money.with_margin(1250)
    assert len(case.seen) == 1
    assert result["status"] == 424
    assert result["whose_error"] == "provider"
    assert result["body"] == body
    assert result["cost_usd"] == (0 if lost_receipt else charged / 1_000_000)
    assert "scrapecreators.linkedin.user.profile" in result["suggestion"]
    assert "nothing was charged" not in result["suggestion"]


async def test_mcp_provider_failure_does_not_call_a_zero_reservation_uncharged(catalog_provider_failure, monkeypatch):
    from treg.application.call import service

    set_header = service._set_response_header

    def with_zero_reservation(response, name, value=None):
        return set_header(response, name, "0" if name == "X-Treg-Reserved-Micro" else value)

    monkeypatch.setattr(service, "_set_response_header", with_zero_reservation)
    result = await catalog_provider_failure.call()
    assert result["status"] == 503
    assert result["reserved_usd"] == 0
    assert "cost_usd" not in result
    assert "nothing was charged" not in result["suggestion"]


async def test_mcp_provider_failure_excludes_alternatives_indexed_under_a_secondary_capability(
    catalog_provider_failure, monkeypatch,
):
    from treg.infra.db import session_maker
    from treg.models import CapabilityPin

    case = catalog_provider_failure
    monkeypatch.setattr(case.settings, "platform_providers", "apollo,harvestapi,hunter")
    monkeypatch.setattr(case.settings, "platform_key_apollo", "test-key")
    monkeypatch.setattr(case.settings, "platform_key_harvestapi", "test-key")
    async with session_maker() as db:
        db.add(CapabilityPin(org_id=case.org_id, capability="linkedin.user.profile", provider="scrapecreators"))
        await db.commit()

    result = await case.call(endpoint_id="apollo.people.enrich", query={"email": "person@example.com"})
    assert len(case.seen) == 1
    assert result["status"] == 503
    assert "hunter." in result["suggestion"]
    assert "harvestapi.linkedin.user.profile" not in result["suggestion"]
    [event] = case.events
    assert event["suggested_count"] == 1
    assert event["suggested_ids"][0].startswith("hunter.")


async def test_mcp_failed_poll_does_not_suggest_a_new_search(catalog_provider_failure, monkeypatch):
    from treg.infra.db import session_maker
    from treg.models import AsyncResourceRecord

    case = catalog_provider_failure
    endpoint_id = "enrow.people.email.find.get"
    monkeypatch.setattr(case.settings, "platform_providers", "enrow,hunter")
    monkeypatch.setattr(case.settings, "platform_key_enrow", "test-key")
    async with session_maker() as db:
        db.add(AsyncResourceRecord(org_id=case.org_id, provider="enrow", resource_kind=f"poll:{endpoint_id}",
                                   resource_id="test-search", source_call_id="test-submission"))
        await db.commit()

    result = await case.call(endpoint_id=endpoint_id, query={"id": "test-search"})
    [request] = case.seen
    assert request.method == "GET"
    assert request.url.params["id"] == "test-search"
    assert result["status"] == 503
    assert result["whose_error"] == "provider"
    assert result["call_id"]
    assert "suggestion" not in result
    assert case.events == []


async def test_mcp_provider_failure_excludes_alternatives_shadowed_by_team_tools(clients, catalog_provider_failure):
    case = catalog_provider_failure
    shadowed = "hunter.people.email.find"
    response = await clients.post("/tools", json={"name": shadowed, "base_url": "http://upstream"})
    assert response.status_code == 200, response.text

    result = await case.call()
    assert result["status"] == 503
    assert shadowed not in result["suggestion"]
    assert "anymailfinder.people.email.find" in result["suggestion"]
    [event] = case.events
    assert event["suggested_ids"] == ["anymailfinder.people.email.find"]


@pytest.mark.parametrize(("account", "available"), [
    ("missing-pair", False), ("primary-pair", True), ("backup-missing-pair", False), ("backup-pair", True),
])
async def test_mcp_provider_failure_requires_a_complete_paired_account(
    catalog_provider_failure, monkeypatch, account, available,
):
    case = catalog_provider_failure
    monkeypatch.setattr(case.settings, "platform_providers", "hunter,tomba")
    monkeypatch.setattr(case.settings, "platform_key_tomba_secret", "test-pair" if account == "primary-pair" else "")
    backup = {"platform_key_tomba": "test-backup-key"}
    if account == "backup-pair":
        backup["platform_key_tomba_secret"] = "test-backup-pair"
    accounts = {"tomba": {"backup": backup}} if account.startswith("backup") else {}
    monkeypatch.setattr(case.settings, "platform_accounts", json.dumps(accounts))

    result = await case.call(endpoint_id="hunter.people.email.find")
    assert len(case.seen) == 1
    assert result["status"] == 503
    if available:
        assert "tomba." in result["suggestion"]
        [event] = case.events
        assert event["suggested_ids"][0].startswith("tomba.")
    else:
        assert "suggestion" not in result
        assert case.events == []


async def test_mcp_call_distinguishes_pool_saturation_from_provider_failure(
    catalog_provider_failure, monkeypatch,
):
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    from treg.application.call import service

    async def no_pool_slot(*args, **kwargs):
        raise PoolTimeoutError("database pool timed out")

    case = catalog_provider_failure
    monkeypatch.setattr(service, "resolve_marketplace_target", no_pool_slot)
    result = await case.call()
    assert result["status"] == 503
    assert result["whose_error"] == "treg"
    assert result["body"]["treg_saturated"] is True
    assert result["retry_after"] == "2"
    assert result["call_id"]
    assert "suggestion" not in result
    assert case.seen == case.events == []


async def test_mcp_team_tool_preserves_downstream_treg_saturation(clients, catalog_provider_failure):
    case = catalog_provider_failure
    response = await clients.post("/tools", json={"name": _FAILING_CATALOG_ENDPOINT, "base_url": "http://upstream"})
    assert response.status_code == 200, response.text

    body = {"treg_saturated": True}
    result = await case.call(body=body, response_headers={"Retry-After": "2"})
    [request] = case.seen
    assert request.url.host == "upstream"
    assert result["status"] == 503
    assert result["whose_error"] == "provider"
    assert result["body"] == body
    assert result["retry_after"] == "2"
    assert result["call_id"]
    assert "suggestion" not in result
    assert case.events == []


@pytest.mark.parametrize("kind", ["review", "mark", "feedback"])
async def test_team_mcp_2xx_empty_composes_with_invitations(clients, monkeypatch, kind):
    from treg import analytics, hints
    from treg.application.call import service as call_service
    from treg.config import get_settings

    from test_marketplace_call import _fake_relay
    from test_mcp_directory import _call_tool, paired_mcp_session

    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA", "SYNTHETIC-TOMBA-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "SYNTHETIC-TOMBA-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tomba")
    get_settings.cache_clear()
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *args, **kw: events.append((args, kw)))
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"email":null}}'))
    try:
        monkeypatch.setattr(hints, "sampled", lambda candidate, _ref: candidate == kind)

        args = {
            "endpoint_id": "tomba.people.email.find",
            "params": {"full_name": "Example Person", "domain": "example.com"},
            "idempotency_key": f"empty-invite-{kind}",
        }
        async with paired_mcp_session() as client:
            result = await _call_tool(client, "call", args, clients.headers["X-Treg-Token"], path="/mcp/")

        empty_prefix = "The provider returned no match. cost_usd shows what was billed."
        assert result["status"] == 200, result
        assert result["result_state"] == "empty"
        assert result["routed_tool"] == "treg.people.email.find"
        assert "try other providers automatically" in result["suggestion"]
        assert result["hint"].startswith(empty_prefix)

        if kind == "review":
            assert result["hint"] == f"{empty_prefix} {hints.review_hint(result['call_id'])}"
        elif kind == "mark":
            assert result["hint"] == f"{empty_prefix} {hints.mark_hint(result['call_id'])[1]}"
        elif kind == "feedback":
            assert result["hint"] == f"{empty_prefix} {hints.HINT}"

        attached = [a[2] for a, _ in events if a[1] == "hint_attached"]
        assert len(attached) == 1
        assert attached[0]["kind"] == kind
        assert attached[0]["call_ref"] == result["call_id"]
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(("provider", "status", "params", "response", "mapped", "hit"), [
    ("tomba", 200, {"full_name": "Taylor Example", "domain": "example.org"},
     {"data": {"email": None}}, {"full_name": "Taylor Example", "domain": "example.org"},
     {"data": {"email": "taylor@example.org"}}),
    ("tavily", 200, {"query": "coastal weather stations", "max_results": 3, "include_usage": True},
     {"results": [], "usage": {"credits": 1}}, {"q": "coastal weather stations", "limit": 3},
     {"results": [{"url": "https://example.org/weather"}], "usage": {"credits": 1}}),
    ("tomba", 429, {"full_name": "Taylor Example", "domain": "example.org"},
     {"error": "rate limit"}, {"full_name": "Taylor Example", "domain": "example.org"}, None),
    ("tomba", 503, {"full_name": "Taylor Example", "domain": "example.org"},
     {"error": "unavailable"}, {"full_name": "Taylor Example", "domain": "example.org"}, None),
    ("tomba", 200, {"full_name": "Taylor Example", "domain": "example.org"},
     {"data": {"email": "taylor@example.org"}}, None, None),
    ("dataforseo", 200, [{"keyword": "coastal weather stations", "location_code": 2840,
                          "language_code": "en", "depth": 20}],
     {"tasks": [{"status_code": 40501, "result": None}], "cost": 0},
     {"q": "coastal weather stations", "language": "en", "limit": 20}, None),
    # one provider field for a country or a state: the adapter's `in_read` says which it holds
    ("predictleads", 200, {"company_id_or_domain": "example.org", "location": "Texas", "active_only": True},
     {"data": []}, {"domain": "example.org", "country": "US", "location": "Texas"}, None),
], ids=["get-empty", "post-empty", "rate-limited", "unavailable", "success", "failed-2xx", "read-back"])
async def test_routed_call_template(clients, monkeypatch, provider, status, params, response, mapped, hit):
    from treg.application.call import service
    from treg.config import get_settings

    from test_marketplace_call import _fake_relay
    from test_mcp_directory import _checked_call_reply, paired_mcp_session

    capability = {"tomba": "people.email.find", "tavily": "web.search", "dataforseo": "google.serp.organic",
                  "predictleads": "companies.jobs.search"}[provider]
    endpoint_id = "predictleads.companies.job_openings" if provider == "predictleads" else f"{provider}.{capability}"
    routed = f"treg.{capability}"
    with monkeypatch.context() as env:
        env.setenv(f"TREG_PLATFORM_KEY_{provider.upper()}", "test-key")
        env.setenv(f"TREG_PLATFORM_KEY_{provider.upper()}_SECRET", "test-secret")
        env.setenv("TREG_PLATFORM_PROVIDERS", provider)
        env.setattr(service, "relay", _fake_relay(status, json.dumps(response).encode()))
        get_settings.cache_clear()
        try:
            token = clients.headers["X-Treg-Token"]
            async with paired_mcp_session() as client:
                result = await _checked_call_reply(client, "call", {
                    "endpoint_id": endpoint_id, "params": params, "max_cost_usd": 0.5,
                }, token, path="/mcp/")
                assert result["status"] == status and result["routed_tool"] == routed, result
                if mapped is None:
                    assert "call_template" not in result
                    assert "Prefer it next time" in result["suggestion"]
                    return
                if provider == "dataforseo":
                    assert result["upstream_failed"]
                    assert "result_state" not in result
                if hit is not None:
                    assert result["result_state"] == "empty"
                assert "`call_template` directly to `call(...)`" in result["suggestion"]
                args = json.loads(result["call_template"])
                assert args == {"endpoint_id": routed, "method": "POST", "params": mapped, "max_cost_usd": 0.5}
                if hit is not None:
                    env.setattr(service, "relay", _fake_relay(200, json.dumps(hit).encode()))
                    retry = await _checked_call_reply(client, "call", args, token, path="/mcp/")
                    assert retry["status"] == 200 and retry["body"]["_treg"]["served_by"] == endpoint_id, retry
        finally:
            get_settings.cache_clear()


@pytest.fixture
def call_with_routed_reply(monkeypatch):
    from types import SimpleNamespace

    from treg import mcp

    async def org(_grant):
        return 1, "example", None

    monkeypatch.setattr(mcp, "_resolve_org", org)

    async def call(response, **args):
        stub_mcp_calls(monkeypatch, lambda _request: response)
        ctx = SimpleNamespace(headers={"authorization": "Bearer test"})
        return await mcp.call(ctx=ctx, **args)

    return call


@pytest.mark.parametrize("provider, params, kwargs", [
    ("tomba", {"full_name": "Taylor Example", "domain": "example.org", "first_name": "Another"}, {}),
    ("tomba", {"first_name": "Taylor", "domain": "example.org"}, {}),
    ("tomba", {"full_name": ["Taylor Example", "Another Example"], "domain": "example.org"}, {}),
    ("tomba", {"full_name": "Taylor Example", "domain": "example.org"}, {"headers": {"Authorization": "test-key"}}),
    ("tomba", {"full_name": "Taylor Example", "domain": "example.org"}, {"body": "provider payload"}),
    ("prospeo", {"data": {"full_name": "Taylor Example", "company_website": "example.org", "person_id": "42"}}, {}),
    ("prospeo", {"data": {"full_name": "Taylor Example", "company_website": "example.org"}, "enrich_mobile": True}, {}),
], ids=["unmapped", "incomplete", "repeated", "headers", "raw-body", "nested-extra", "changed-fixed-value"])
async def test_routed_call_template_keeps_catalog_guidance_when_inputs_cannot_map(
    call_with_routed_reply, provider, params, kwargs,
):
    import httpx

    routed = "treg.people.email.find"
    response = httpx.Response(503, json={"error": "unavailable"}, headers={"X-Treg-Routed-Tool": routed})
    result = await call_with_routed_reply(response, endpoint_id=f"{provider}.people.email.find", params=params, **kwargs)

    assert result["routed_tool"] == routed
    assert "call_template" not in result
    assert result["suggestion"] == (f"This provider is unavailable. Check catalog_get(endpoint_id={routed!r}) "
                                    f"for its inputs, then call {routed} for automatic fallback.")


@pytest.mark.parametrize("endpoint,args,expected", [
    ("tikhub.bilibili-web-fetch-comment-reply", {}, ("Required", "params.bv_id", "params.rpid")),
    ("perplexity.web.research.status", {}, ("Required: params.id.",)),
    ("perplexity.web.research.status", {"params": {"id": "%2e%2e"}}, ("params.id", "path segment")),
    ("contextdev.web.map", {}, ("Required: params.domain, params.maxLinks.",)),
    ("contextdev.web.map", {"params": {"domain": "example.org", "maxLinks": "private-input"}},
     ("params.maxLinks", "10, 25, 50, 100")),
    ("contextdev.web.map", {"params": {"domain": ["private-input", "private-input"]}},
     ("params.domain", "once")),
    ("contextdev.web.map", {"params": {"unknown": "private-input"}},
     ("Undeclared", "params.unknown", "Accepted", "params.domain", "params.maxLinks")),
    ("contextdev.web.map", {"params": {"--query private-input": "private-input"}},
     ("Undeclared", "Accepted", "params.domain")),
    ("justoneapi.douyin-hot-search-v1", {"params": {"contentType": "private-input"}},
     ("params.contentType", "ALL", "FASHION")),
    ("apollo.people.phone.find", {"query": {"poll_only": "private-input"}},
     ("query.poll_only", "true")),
    ("apollo.people.phone.find", {"params": {"poll_only": "private-input"}},
     ("query={...}", "not a request body")),
    ("filtrat-finder.companies.enrich", {}, ("Required", "params.mode", "params.url")),
    ("filtrat-finder.companies.enrich", {"body": '["private-input"]'}, ("JSON object", "params")),
    ("companyenrich.companies.similar", {"params": {"domains": ["private-input"]}},
     ("Undeclared", "Move params.domains to params.lookalike.domains", "Required", "Accepted", "params.filter")),
    ("companyenrich.companies.similar", {}, ("Required", "params.lookalike.domains")),
    ("companyenrich.companies.search", {"params": {"expand": ["private-input"]}},
     ("params.expand", "financial", "technologies", "workforce")),
    ("companyenrich.companies.search", {"params": {"pageSize": "private-input"}},
     ("params.pageSize", "whole number")),
    ("dropcontact.people.email.find", {"params": {"data": "private-input"}}, ("params.data", "an array")),
    ("dropcontact.people.email.find", {"params": {"data": []}}, ("params.data", "exactly 1")),
    ("dropcontact.people.email.find", {"params": {"data": [{"other": "private-input"}]}},
     ("params.data.0", "at least one of", "first_name", "last_name", "full_name")),
    ("instagram.user-messages", {"authorization_method": "private-input"},
     ("authorization_method", "instagram-login", "facebook-page")),
    ("tikhub.tiktok.video.comments", {"authorization_method": "private-input"}, ("Omit authorization_method",)),
    ("treg.people.email.find", {"headers": {"X-Treg-Route-Max-Cost": "private-input"}},
     ("headers.x-treg-route-max-cost", "USD number")),
    ("treg.people.email.find", {"headers": {"X-Treg-Route-Min-Results": "private-input"}},
     ("headers.x-treg-route-min-results", "whole number")),
    ("treg.people.email.find", {"headers": {"X-Treg-Route-Domain-Match": "private-input"}},
     ("headers.x-treg-route-domain-match", "strict", "off")),
])
async def test_parameter_recovery_leads_with_the_catalog_constraint(clients, monkeypatch, endpoint, args, expected):
    from treg.config import get_settings

    monkeypatch.setattr(get_settings(), "param_check", "refuse")
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {"endpoint_id": endpoint, **args}, token)

    assert out["status"] == 400 and out["whose_error"] == "treg", out
    assert "private-input" not in json.dumps(out) and "%2e%2e" not in json.dumps(out)
    hint = out["hint"]
    assert len(hint) <= 500 and not any(cli in hint for cli in ("--query", "--method", "queryParams.", "pathParams."))
    assert all(part in hint.partition("Use ")[0] for part in expected), (hint, out["body"])


@pytest.mark.parametrize("endpoint,params,required", [
    ("filtrat.people.email.verify", {"email": "private-input"}, "resolve_catchall=false"),
    ("filtrat.people.email.verify.resolve_catchall", {"email": "private-input"}, "resolve_catchall=true"),
    ("harvestapi.linkedin.user.profile.main", {"publicIdentifier": "private-input"}, 'main="true"'),
    ("firecrawl.web.scrape", {"url": "private-input"}, "parsers=[]"),
    ("firecrawl.web.crawl", {"url": "private-input", "limit": 1}, 'scrapeOptions={"parsers":[]}'),
])
async def test_parameter_recovery_supplies_only_the_missing_catalog_literal(clients, endpoint, params, required):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {"endpoint_id": endpoint, "params": params}, token)

    assert out["status"] == 400 and out["whose_error"] == "treg"
    assert out["hint"].startswith(f"Required: params.{required}. ")
    assert "Keep your original input values. Use `call_template` for the retry arguments." in out["hint"]
    assert "call_template" in out and "private-input" not in json.dumps(out)


@pytest.mark.parametrize("selector", [{}, {"enrich_mobile": False}], ids=["missing", "wrong"])
async def test_parameter_recovery_uses_json_for_platform_selectors(clients, monkeypatch, selector):
    from treg.config import get_settings

    monkeypatch.setenv("TREG_PLATFORM_KEY_PROSPEO", "test-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "prospeo")
    monkeypatch.setenv("TREG_PARAM_CHECK", "log")
    get_settings.cache_clear()
    endpoint = "prospeo.people.phone.find"
    params = {"data": {"full_name": "private-input"}, "only_verified_email": False,
              "only_verified_mobile": True, **selector}
    token = clients.headers["X-Treg-Token"]
    try:
        raw = await clients.post(f"/call/{endpoint}", json=params)
        async with mcp_session(clients) as client:
            out = await _call_tool(client, "call", {"endpoint_id": endpoint, "params": params}, token)
    finally:
        get_settings.cache_clear()

    assert raw.status_code == out["status"] == 400 and raw.json() == out["body"]
    assert "fixes body.enrich_mobile to true;" in raw.json()["detail"]["message"]
    assert "fixes params.enrich_mobile to true;" in out["hint"]
    assert "True" not in out["hint"] and "private-input" not in json.dumps(out)


@pytest.mark.parametrize("endpoint,key", [
    ("litescrape.google.serp.maps", "query"),
    ("litescrape.web.fetch", "unknown"),
])
async def test_parameter_recovery_keeps_accepted_keys_visible(clients, endpoint, key):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {"endpoint_id": endpoint, "params": {key: "private-input"}}, token)

    assert out["status"] == 400 and "private-input" not in json.dumps(out)
    reason = out["hint"].partition(" Send ")[0]
    assert len(reason) <= 480 and f"Undeclared: params.{key}." in reason
    accepted = reason.split("Accepted: ")[1]
    if endpoint == "litescrape.google.serp.maps":
        assert "params.q," in accepted and accepted.endswith("params.z.") and "…" not in accepted
    else:
        assert accepted.startswith("params.url, ") and "params.engine," in accepted and accepted.endswith(", …")


def test_parameter_recovery_uses_catalog_constraints_in_the_refused_slot():
    from treg import mcp

    ep = {
        "id": "test",
        "fixed_inputs": {"pathParams.id": "true", "body.mode": False},
        "input": {
            "queryParams": {"mode": {"enum": ["簡"]}, "choice": {"enum": [1, 2], "default": 1}},
            "body": {"type": "object", "properties": {
                "id": {"example": 123}, "mode": {"default": True},
                "options": {"properties": {"enabled": {"enum": [True]}}},
                "mixed": {"type": ["array", "string"], "maxItems": 0},
            }},
        },
    }
    message = "requires --query id=<value> --query mode=<value> --query choice=<value>"
    assert mcp._text_parameter_guidance(ep, message, "query", "body") == (
        "url", 'Required: query.id="true", query.mode="簡", query.choice.')
    fields = {"missing": ["id", "mode", "options", "mixed"], "requires": {"options": ["options.enabled"]}}
    assert mcp._refused_fields(fields, "body", ep=ep, slot_kind="body") == (
        "Required: body.id, body.mode=false, body.options.enabled=true, body.mixed.")


def test_parameter_recovery_caps_accepted_keys_after_prioritizing_required_fields():
    from treg import mcp

    optional = [f"k{i}" for i in range(24)]
    accepted = [*optional, "z", "a"]
    ep = {"input": {"body": {key: {"required": key in ("z", "a")} for key in accepted}}}
    fields = {"undeclared": ["other"], "accepted": accepted}
    reason = mcp._refused_fields(fields, "params", ep=ep, slot_kind="body")
    assert reason == ("Undeclared: params.other. Accepted: params.z, params.a, "
                      + ", ".join(f"params.{key}" for key in optional[:23]) + ", ….")


@pytest.mark.parametrize("parameter,value,message,reason", [
    ("body.mode", True, "", "params.mode: Expected true"),
    ("body.mode", False, "", "params.mode: Expected false"),
    ("body.mode", "true", "", 'params.mode: Expected "true"'),
    ("body.mode", [], "", "params.mode: Expected []"),
    ("body.mode", True, "fixes body.mode to True; retry", "This endpoint fixes params.mode to true; retry"),
    ("mode", "true", "requires mode='true'; retry", 'params.mode: requires mode="true"; retry'),
    ("queryParams.mode", "true", "requires query parameter mode=true", 'query.mode: Expected "true"'),
])
def test_parameter_recovery_formats_expected_as_json(parameter, value, message, reason):
    from treg import mcp

    ep = {"id": "test", "method": "POST"}
    detail = {"parameter": parameter, "expected": value, "message": message}
    parts = mcp.catalog_store.call_template_parts(ep, merge_path_params=True)
    assert mcp._parameter_guidance(ep, detail, parts)[1] == reason


async def test_parameter_recovery_for_duplicate_fields_in_a_raw_json_body(clients):
    from types import SimpleNamespace

    from treg import mcp

    # The transport may parse a JSON string as a dict before the tool sees its duplicate keys.
    ctx = SimpleNamespace(headers={"authorization": "Bearer " + clients.headers["X-Treg-Token"]})
    out = await mcp.call("filtrat-finder.companies.enrich", body='{"mode":"private-input","mode":"json"}', ctx=ctx)
    assert out["status"] == 400 and "private-input" not in json.dumps(out)
    assert "params.mode" in out["hint"] and "once" in out["hint"]


async def test_parameter_recovery_uses_the_verified_email_and_the_declared_quantity(clients, monkeypatch):
    from treg.application.call.resolve import team_label
    from treg.config import get_settings

    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "test-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai")
    get_settings.cache_clear()
    token = clients.headers["X-Treg-Token"]
    me = (await clients.get("/auth/me")).json()
    label = team_label(me["org_id"])
    try:
        async with mcp_session(clients) as client:
            email = await _call_tool(client, "call", {
                "endpoint_id": "crawl4ai.watch.create",
                "params": {"agent": label, "url": "https://example.org", "notify": {"email": "private-input"}},
            }, token)
            quantity = await _call_tool(client, "call", {
                "endpoint_id": "crawl4ai.watch.budget.add", "query": {"label": label},
                "body": {"credits": 987654, "ref": "private-input"},
            }, token)
    finally:
        get_settings.cache_clear()
    for out in (email, quantity):
        assert out["status"] == 400 and "call_template" not in out and "catalog_get" in out["hint"], out
        assert "private-input" not in json.dumps(out) and "987654" not in json.dumps(out)
    assert "params.notify.email" in email["hint"] and me["email"] in email["hint"]
    assert "body.credits" in quantity["hint"] and "1 to 100000" in quantity["hint"]


async def test_parameter_recovery_names_method_specific_fields(clients, instagram_apps):
    from test_instagram_oauth_architecture import _complete

    await _complete(clients, {"provider": "instagram", "capability": "manage"})
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {
            "endpoint_id": "instagram.user-messages", "authorization_method": "instagram-login",
            "params": {"ig_user_id": "17841400000000000", "page_id": "private-input"},
        }, token)
    assert out["status"] == 400 and "private-input" not in json.dumps(out)
    assert all(word in out["hint"] for word in ("params.page_id", "authorization_method", "facebook-page"))


async def test_replayed_parameter_refusal_keeps_the_replay_hint(call_with_routed_reply):
    import httpx

    response = httpx.Response(400, json={"detail": "tikhub.tiktok.video.comments requires --query aweme_id=<value>"},
                              headers={"X-Treg-Error": "1", "X-Treg-Idempotent-Replay": "true"})
    result = await call_with_routed_reply(response, endpoint_id="tikhub.tiktok.video.comments")
    assert "stored answer" in result["hint"] and "call_template" not in result


async def _routed_refusal(clients, endpoint, **args):
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call", {"endpoint_id": endpoint, **args}, token)
    assert out["status"] == 422 and out["whose_error"] == "treg", out
    return out


@pytest.mark.parametrize("endpoint,params,code", [
    ("treg.people.email.find:flash", {"full_name": "Example"}, "identity_incomplete"),
    ("treg.people.search:free", {"q": 42, "platform": "private-input"}, "invalid_identity"),
])
async def test_routed_422_identity_recovery_keeps_the_variant(clients, endpoint, params, code):
    out = await _routed_refusal(clients, endpoint, params=params)
    detail = out["body"]["detail"]
    assert detail["error"] == code
    hint = out["hint"]
    assert "params" in hint and "call_template" in hint
    template = json.loads(out["call_template"])
    assert template["endpoint_id"] == endpoint and template["params"]
    if code == "identity_incomplete":
        assert "exactly one" in hint
        assert all("{" + ", ".join(keys) + "}" in hint for keys in detail["variants"])
    else:
        assert all(f"params.{item['field']}" in hint and item["type"] in hint for item in detail["invalid"])
        assert "placeholder" in hint and "omit" in hint.lower()
        assert "private-input" in json.dumps(detail) and "private-input" not in hint


async def test_routed_422_template_keeps_header_only_free_route(clients):
    from treg import mcp

    endpoint = "treg.companies.jobs"
    out = await _routed_refusal(clients, endpoint, headers={"x-treg-ROUTE": "free", "X-Extra": "private-input"})
    template = json.loads(out["call_template"])
    assert template["endpoint_id"] == endpoint and template["headers"] == {"X-Treg-Route": "free"}
    ep = mcp.catalog_store.load().by_id[endpoint]
    assert template["params"] == mcp.catalog_store.zero_price_example(ep)["test_request"]["body"]
    assert "private-input" not in out["call_template"]


@pytest.mark.parametrize("params,code,fields", [
    ({"cursor": "private-input"}, "route_cursor_invalid", []),
    ({"offset": 10, "page": 2}, "route_paging_unsupported", ["offset", "page"]),
])
async def test_routed_422_paging_recovery(clients, params, code, fields):
    out = await _routed_refusal(clients, "treg.people.search", params=params)
    assert out["body"]["detail"]["error"] == code
    assert all(word in out["hint"] for word in (*fields, "params.cursor", "output.next_cursor", "same", "null"))
    assert "call_template" not in out and "private-input" not in out["hint"]


@pytest.mark.parametrize("option,value,code", [
    ("Verify", "name", "route_verify_unsupported"),
    ("Confirm", "true", "route_confirm_unsupported"),
    ("Decisive", "true", "route_decisive_unsupported"),
    ("Domain-Match", "strict", "route_domain_match_unsupported"),
    ("Ad-Hashes", "true", "route_ad_hashes_unsupported"),
    ("Upgrade", "private-input", "route_upgrade_unsupported"),
])
async def test_routed_422_header_recovery(clients, option, value, code):
    header = f"X-Treg-Route-{option}"
    out = await _routed_refusal(clients, "treg.web.search", headers={header: value})
    assert out["body"]["detail"]["error"] == code
    assert header in out["hint"] and "headers" in out["hint"] and "remove" in out["hint"].lower()
    assert "private-input" not in out["hint"] and "call_template" not in out


@pytest.mark.parametrize("endpoint,option,value", [
    ("treg.people.phone.find", "Verify", "name"),
    ("treg.people.email.find", "Verify", "strict"),
    ("treg.people.email.find", "Confirm", "true"),
    ("treg.people.email.find", "Domain-Match", "strict"),
    ("treg.people.email.verify", "Decisive", "true"),
])
async def test_routed_422_waterfall_recovery_keeps_the_requested_check(clients, endpoint, option, value):
    header = f"X-Treg-Route-{option}"
    headers = {header: value, "X-Treg-Route-Waterfall": "0"}
    out = await _routed_refusal(clients, endpoint, headers=headers)
    assert "call_template" not in out
    assert header in out["hint"] and "X-Treg-Route-Waterfall" in out["hint"] and "remove" in out["hint"].lower()


@pytest.mark.parametrize("variant,headers,dropped,expected", [
    (":free", {}, [], (":free", "approval", "max_cost_usd")),
    ("", {"X-Treg-Route": "free"}, [], ("X-Treg-Route", "approval")),
    ("", {}, [{"strict": True, "why": "cannot express country (X-Treg-Route-Strict-Filters)"}],
     ("country", "X-Treg-Route-Strict-Filters", "looser")),
    ("", {}, [{"strict": True, "why": "cannot express platform, which the contract requires when sent"}],
     ("platform", "filter")),
    ("", {}, [{"why": "cannot scope by title"}], ("title", "fewer")),
    ("", {"x-treg-route-exclude": "example"}, [{"why": "cannot scope by title"}],
     ("X-Treg-Route-Exclude", "fewer")),
    ("", {"X-Treg-Route-Exclude": "example"}, [], ("X-Treg-Route-Exclude",)),
    ("", {}, [{"why": "needs {work email}"}], ("work email", "catalog_get")),
    ("", {}, [], ("full_name", "catalog_get")),
])
async def test_routed_422_no_candidate_recovery(call_with_routed_reply, variant, headers, dropped, expected):
    detail = {"error": "no_route_candidate", "identity_variant": ["full_name"], "dropped": dropped}
    response = httpx.Response(422, json={"detail": detail}, headers={"X-Treg-Error": "1"})
    out = await call_with_routed_reply(response, endpoint_id="treg.people.search" + variant, headers=headers)
    assert all(word in out["hint"] for word in expected)
    if dropped and dropped[0].get("strict") and "looser" not in expected:
        assert "Strict-Filters" not in out["hint"]
    assert "call_template" not in out and out["body"]["detail"] == detail


@pytest.mark.parametrize("code,expected", [
    ("route_sponsored_unsupported", (":free", "X-Treg-Route-Verify", "X-Treg-Route-Upgrade")),
    ("route_caller_fault", ("provider_response", "request")),
    ("route_not_found", ("target",)),
])
async def test_routed_422_recovery_omits_raw_provider_text(call_with_routed_reply, code, expected):
    detail = {"error": code, "provider_response": "private-input"}
    response = httpx.Response(422, json={"detail": detail}, headers={"X-Treg-Error": "1"})
    out = await call_with_routed_reply(response, endpoint_id="treg.people.search")
    assert all(word in out["hint"] for word in expected)
    assert "private-input" not in out["hint"] and "call_template" not in out and out["body"]["detail"] == detail


@pytest.mark.parametrize("field,rule,reason", [
    ("title", "array_length", "takes at most 5 titles"), ("limit", "range", "needs limit from 1 to 5"),
    ("full_name", "type", "must be text"),
])
async def test_routed_422_catalog_parameter_recovery(call_with_routed_reply, field, rule, reason):
    detail = {"error": "catalog_parameter_invalid", "rule": rule, "parameter": f"body.{field}", "message": reason}
    response = httpx.Response(422, json={"detail": detail}, headers={"X-Treg-Error": "1"})
    out = await call_with_routed_reply(response, endpoint_id="treg.people.search:free")
    assert f"params.{field}" in out["hint"] and reason in out["hint"]
    assert json.loads(out["call_template"])["endpoint_id"] == "treg.people.search:free"


@pytest.mark.parametrize("kind,prior", [("hub", None), ("routed", "Keep the free handoff guidance.")])
def test_routed_422_skips_hubs_and_existing_guidance(kind, prior):
    from treg import mcp

    out = {"whose_error": "treg", "body": {"detail": {"error": "identity_incomplete", "variants": [["q"]]}}}
    if prior:
        out["hint"] = prior
    ep = {"id": "example.search", "kind": kind, "method": "POST"}
    assert mcp._call_recovery_guidance(out, httpx.Response(422), ep) is None
    assert out.get("hint") == prior and "call_template" not in out


async def test_routed_call_template_preserves_parameter_recovery(call_with_routed_reply):
    import httpx

    from treg import mcp

    endpoint_id, routed = "tomba.people.email.find", "treg.people.email.find"
    response = httpx.Response(400, json={"detail": {"error": "catalog_parameter_invalid", "parameter": "queryParams.domain"}},
                              headers={"X-Treg-Routed-Tool": routed, "X-Treg-Error": "1"})

    result = await call_with_routed_reply(response, endpoint_id=endpoint_id,
                                          params={"full_name": "Taylor Example", "domain": "example.org"})

    assert result["routed_tool"] == routed
    assert result["call_template"] == mcp._recovery_call_template(mcp.catalog_store.load().by_id[endpoint_id], "url")
    assert "Use `call_template` for the retry arguments." in result["hint"]
    assert f"catalog_get(endpoint_id={routed!r})" in result["suggestion"]


@pytest.mark.parametrize(("endpoint_id", "routed", "params", "expected"), [
    ("bravesearch.web.search", "treg.web.search", {"q": "python", "count": 3}, {"q": "python", "limit": 3}),
    ("fetchinio.linkedin.user.profile", "treg.linkedin.user.profile",
     {"profileUrlOrUrn": "https://www.linkedin.com/in/patrickcollison"},
     {"linkedin_url": "https://www.linkedin.com/in/patrickcollison"}),
    ("fetchinio.linkedin.user.profile", "treg.linkedin.user.profile",
     {"profileUrlOrUrn": "patrickcollison"},
     {"linkedin_handle": "patrickcollison"}),
    ("crawl4ai.x.user.posts", "treg.x.user.posts", {"username": "elonmusk"}, None),
    ("pdl.companies.enrich", "treg.companies.enrich", {"website": "https://stripe.com/about"}, None),
    ("pdl.companies.enrich", "treg.companies.enrich", {"website": "stripe.com"}, {"domain": "stripe.com"}),
    ("keenable.web.fetch", "treg.web.extract", {"url": "https://example.com", "live": False},
     {"url": "https://example.com"}),
], ids=[
    "get-int-filter", "many-to-one-url", "many-to-one-handle", "many-to-one-ambiguous",
    "domain-rejects-url", "domain-no-same-name-leak", "non-string-query-const",
])
async def test_routed_call_template_coercion_and_many_to_one_safety(
    call_with_routed_reply, endpoint_id, routed, params, expected,
):
    import httpx

    response = httpx.Response(503, json={"error": "unavailable"}, headers={"X-Treg-Routed-Tool": routed})
    result = await call_with_routed_reply(response, endpoint_id=endpoint_id, params=params)
    assert result["routed_tool"] == routed
    if expected is None:
        assert "call_template" not in result
        return
    args = json.loads(result["call_template"])
    assert args == {"endpoint_id": routed, "method": "POST", "params": expected}
    for key, value in expected.items():
        assert type(args["params"][key]) is type(value)


async def test_team_call_tools_expose_result_state_in_output_schema():
    from treg import mcp

    tools = {t.name: t for t in await mcp.mcp.list_tools()}
    for name in ("call", "call_media"):
        assert tools[name].output_schema["properties"]["result_state"]["anyOf"][0]["const"] == "empty"
        assert "reserved_usd" in tools[name].output_schema["properties"]
    assert tools["call"].output_schema["properties"]["call_template"]["anyOf"] == [
        {"type": "string"}, {"type": "null"},
    ]
    assert "call_template" not in tools["call_media"].output_schema["properties"]



def test_body_falls_back_to_text_on_deeply_nested_json_recursion_error():
    import httpx

    from treg import mcp

    deep = ("[" * 10_000) + "1" + ("]" * 10_000)
    response = httpx.Response(200, text=deep, headers={"content-type": "application/json"})
    assert mcp._body(response) == deep


async def _record_mcp_result(clients, monkeypatch, source: str | bytes, *, status: int = 200,
                             media_type: bytes | None = None) -> str:
    from test_archive import EP
    from tests.test_marketplace_call import _fake_relay
    from treg import archive, audit
    from treg.api import call_service

    relay = _fake_relay(status, source.encode() if isinstance(source, str) else source)

    async def reply(*args, **kwargs):
        response = await relay(*args, **kwargs)
        if media_type is not None:
            response.raw_headers = ((b"content-type", media_type),)
        return response

    monkeypatch.setattr(call_service, "relay", reply)
    response = await clients.get(f"/call/{EP}?aweme_id=7")
    assert response.status_code == status
    await archive.drain()
    await audit.drain()
    return response.headers["X-Treg-Call-Id"]


@pytest.fixture
def archive_page_reads(monkeypatch):
    from treg.application import call_history

    pages = []
    result = call_history.result

    async def record(db, caller, call_id, *, offset=None, limit=None, **kwargs):
        pages.append({"offset": offset, "limit": limit})
        return await result(db, caller, call_id, offset=offset, limit=limit, **kwargs)

    monkeypatch.setattr(call_history, "result", record)
    return pages


async def test_call_result_outlines_only_the_first_raw_page_and_tracks_aggregate_use(
        clients, shadow, monkeypatch, posthog_events, archive_page_reads):
    from treg.application.call_history import RESULT_PAGE_MAX_CHARS
    from treg.mcp import _SMALL_CLIENT_OUTLINE_MIN_CHARS

    rows = [{"name": "Lin", "markdown": "漢" * 300, "private_field": "private_value"} for _ in range(1_000)]
    source = json.dumps({"items": rows}, ensure_ascii=False)
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        first = await _call_tool(client, "call_result", {
            "call_id": call_id, "max_chars": _SMALL_CLIENT_OUTLINE_MIN_CHARS,
        }, token)
        start = first["page"]["next_offset"]
        later = await _call_tool(client, "call_result", {"call_id": call_id, "offset": start, "max_chars": 20}, token)
        narrow = await _call_tool(client, "call_result", {
            "call_id": call_id, "fields": ["items[].private_field"], "max_items": 1,
        }, token)
    assert list(first)[:4] == ["team", "page", "outline", "result"]
    assert first["result"]["response"]["body_text"] == source[:start]
    assert start == _SMALL_CLIENT_OUTLINE_MIN_CHARS and "fields and max_items" in first["page"]["note"]
    assert first["outline"]["root_keys"] == 1
    markdown = next(item for item in first["outline"]["entries"] if item["path"] == "items[].markdown")
    assert markdown["bytes"] == 1_000 * (300 * 3 + 2)
    assert not later.get("outline") and later["result"]["request"] is None
    assert later["result"]["response"]["body_text"] == source[start:start + 20]
    assert json.loads(narrow["result"]["response"]["body_text"]) == {
        "items": [{"private_field": "private_value"}],
    }
    assert archive_page_reads == [
        {"offset": 0, "limit": _SMALL_CLIENT_OUTLINE_MIN_CHARS},
        {"offset": 0, "limit": RESULT_PAGE_MAX_CHARS},
        {"offset": start, "limit": 20},
        {"offset": 0, "limit": RESULT_PAGE_MAX_CHARS},
    ]
    events = [e["properties"] for e in await posthog_events("mcp_call_result_called")]
    keys = ("projected", "has_outline", "fields_count", "max_items")
    assert [tuple(event[key] for key in keys) for event in events] == [
        (False, True, 0, None), (False, False, 0, None), (True, False, 1, 1),
    ]
    encoded = json.dumps(events)
    assert all(event["call_id"] == call_id for event in events)
    assert all(word not in encoded for word in ("private_field", "private_value"))


async def test_call_result_projects_fields_limits_arrays_and_pages_the_same_projection(clients, shadow, monkeypatch):
    value = {"title": None, "items": [
        {"name": "林", "tags": ["a", "b", "c"], "large": "extra"},
        {"name": "Ada", "tags": ["d", "e", "f"]},
        {"late": 3},
    ]}
    source = json.dumps(value, ensure_ascii=False)
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        async def read(**args):
            return await _call_tool(client, "call_result", {"call_id": call_id, **args}, token)

        whole = await read(fields=[])
        assert whole["result"]["response"]["body_text"] == source
        assert not whole.get("outline")
        selected = await read(fields=["title", "items[].late"])
        assert json.loads(selected["result"]["response"]["body_text"]) == {"title": None, "items": [{"late": 3}]}
        limited = await read(max_items=1)
        assert json.loads(limited["result"]["response"]["body_text"]) == {
            "title": None, "items": [{"name": "林", "tags": ["a"], "large": "extra"}],
        }

        args = {"fields": ["items[].tags[]", "title", "items[].name", "items[].late"], "max_items": 2.0}
        projected = {"title": None, "items": [{"name": "林", "tags": ["a", "b"]}, {"name": "Ada", "tags": ["d", "e"]}]}
        expected = json.dumps(projected, separators=(",", ":"), ensure_ascii=False)
        for offset in range(0, len(expected), 15):
            out = await read(**args, offset=offset, max_chars=15)
            page, response = out["page"], out["result"]["response"]
            assert response["body_text"] == expected[offset:offset + 15]
            assert (out["result"]["request"] is None) is (offset > 0)
            assert page["offset"] == response["offset"] == offset
            assert page["total_chars"] == response["total_chars"] == len(expected)
            assert page["next_offset"] == response["next_offset"] == (
                offset + 15 if offset + 15 < len(expected) else None)
            assert page["missing_fields"] == ["items[].late"]
            assert page["truncated_arrays"] == [
                {"path": "items", "shown": 2, "total": 3},
                {"path": "items[].tags", "shown": 4, "total": 6},
            ]
            if page["next_offset"] is not None:
                assert "same fields and max_items" in page["note"]
        skipped = await read(fields=["items[].late"], max_items=2)
        assert skipped["page"]["missing_fields"] == ["items[].late"]
        assert skipped["page"]["truncated_arrays"] == [{"path": "items", "shown": 0, "total": 3}]
    http = (await clients.get(f"/calls/{call_id}/result", headers={"X-Treg-Token": token})).json()
    assert http["response"]["body_text"] == source and "next_offset" not in http["response"]


async def test_call_result_projects_quoted_paths_and_exact_numbers(clients, shadow, monkeypatch):
    source = '{"market_caps":[[123456789012345.6789,1.00e-8]],"@graph":[{"og:title":"展览","extra":true}],'
    source += '"data.v1":-0,"名称":"示例","unused":0}'
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call_result", {
            "call_id": call_id, "fields": ['["名称"]', '["data.v1"]', '["@graph"][]["og:title"]', "market_caps[][]"],
        }, token)
    assert out["result"]["response"]["body_text"] == (
        '{"market_caps":[[123456789012345.6789,1.00e-8]],"@graph":[{"og:title":"展览"}],"data.v1":-0,"名称":"示例"}')


@pytest.mark.parametrize(("source", "reason"), [
    ("<html>answer</html>", "Stored response is not JSON"),
    ("{malformed", "Stored response is not JSON"),
    ("[" * 1_000 + "]" * 1_000, "JSON nesting is too deep"),
    ('{"value":1e400}', "JSON number is not finite"),
    ('{"value":NaN}', "JSON number is not finite"),
    ('{"value":Infinity}', "JSON number is not finite"),
])
async def test_call_result_projection_requires_bounded_json(clients, shadow, monkeypatch, source, reason):
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call_result", {"call_id": call_id, "max_items": 1}, token)
        raw = await _call_tool(client, "call_result", {"call_id": call_id, "max_chars": 10}, token)
    assert out == {"error": "fields_need_json",
                   "detail": f"{reason}; omit fields and max_items and read with offset and max_chars."}
    assert raw["result"]["response"]["body_text"] == source[:10] and not raw.get("outline")


async def test_call_result_does_not_project_a_partial_archive_read(clients, shadow, monkeypatch, archive_page_reads):
    from treg.application.call_history import RESULT_PAGE_MAX_CHARS
    from treg.mcp import MCP_RESULT_PAGE_CHARS
    from treg.config import get_settings

    source = json.dumps({"text": "x" * RESULT_PAGE_MAX_CHARS})
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", len(source))
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        projected = await _call_tool(client, "call_result", {"call_id": call_id, "fields": ["text"]}, token)
        raw = await _call_tool(client, "call_result", {"call_id": call_id}, token)
    assert projected["error"] == "fields_need_json" and "size limit" in projected["detail"]
    assert raw["page"]["total_chars"] == len(source) and raw["page"]["next_offset"] == MCP_RESULT_PAGE_CHARS
    assert raw["result"]["response"]["body_text"] == source[:MCP_RESULT_PAGE_CHARS] and not raw.get("outline")
    assert archive_page_reads == [
        {"offset": 0, "limit": RESULT_PAGE_MAX_CHARS}, {"offset": 0, "limit": MCP_RESULT_PAGE_CHARS},
    ]


@pytest.mark.parametrize(("source", "media_type", "limit"), [
    ("a: value\n" * 5_000, b"application/yaml", 1),
    ("a: value\n" * 5_000, b"application/yaml", 40_000),
    ('{"name":"single page"}', b"application/json", 40_000),
])
async def test_call_result_only_reads_the_requested_page(clients, shadow, monkeypatch, archive_page_reads,
                                                         source, media_type, limit):
    call_id = await _record_mcp_result(clients, monkeypatch, source, media_type=media_type)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call_result", {"call_id": call_id, "max_chars": limit}, token)
    assert out["result"]["response"]["body_text"] == source[:limit]
    assert "outline" not in out
    assert archive_page_reads == [{"offset": 0, "limit": limit}]


async def test_call_result_still_pages_high_cardinality_json(clients, shadow, monkeypatch):
    from treg.mcp import MCP_RESULT_PAGE_CHARS

    source = json.dumps({f"key{i}": i for i in range(4_097)})
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call_result", {"call_id": call_id}, token)
    assert out["result"]["response"]["body_text"] == source[:MCP_RESULT_PAGE_CHARS]
    assert out["page"]["next_offset"] == MCP_RESULT_PAGE_CHARS and "outline" not in out


async def test_call_result_offloads_medium_json_projection_and_outline(clients, shadow, monkeypatch):
    from threading import get_ident

    from treg import mcp

    source = json.dumps({"text": "x" * 70_000})
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    main_thread = get_ident()
    threads = {}
    outline, project = mcp._outline_result_text, mcp._project_result_text

    def track_outline(text):
        threads["outline"] = get_ident()
        return outline(text)

    def track_project(text, fields, max_items):
        threads["project"] = get_ident()
        return project(text, fields, max_items)

    monkeypatch.setattr(mcp, "_outline_result_text", track_outline)
    monkeypatch.setattr(mcp, "_project_result_text", track_project)
    async with mcp_session(clients) as client:
        assert (await _call_tool(client, "call_result", {"call_id": call_id}, token))["outline"]["entries"]
        assert (await _call_tool(client, "call_result", {
            "call_id": call_id, "fields": ["text"],
        }, token))["result"]["response"]["body_text"]
    assert threads.keys() == {"outline", "project"} and main_thread not in threads.values()


async def test_call_result_does_not_assume_the_receipt_is_a_dict(clients, monkeypatch):
    from treg.application import call_history

    async def read(*args, **kwargs):
        return ["receipt"]

    monkeypatch.setattr(call_history, "result", read)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        out = await _call_tool(client, "call_result", {"call_id": "receipt", "max_items": 1}, token)
    assert out == {"error": "could not read the call", "detail": ["receipt"]}


@pytest.mark.parametrize("mode", ["failed", "expired", "hash-only"])
async def test_call_result_projecting_unavailable_body_keeps_archive_receipt(clients, shadow, monkeypatch, mode):
    from treg import archive
    from treg.config import get_settings

    if mode == "hash-only":
        monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 4)
    call_id = await _record_mcp_result(clients, monkeypatch, '{"title": "stored"}',
                                       status=500 if mode == "failed" else 200)
    if mode == "expired":
        async def expired(*args, **kwargs):
            return None

        monkeypatch.setattr(archive, "resolve_result", expired)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        plain = await _call_tool(client, "call_result", {"call_id": call_id}, token)
        projected = await _call_tool(client, "call_result", {
            "call_id": call_id, "fields": ["title"], "max_items": 2, "offset": 3,
        }, token)
    assert plain == projected
    assert not plain["result"]["stored"] and plain["page"] is None
    assert (mode if mode != "failed" else "not stored") in plain["result"]["note"]


async def test_call_result_validates_projection_before_fetching(clients, posthog_events):
    token = clients.headers["X-Treg-Token"]
    cases = [
        ({"fields": []}, "fields and max_items require call_id"),
        ({"max_items": 1}, "fields and max_items require call_id"),
        ({"call_id": "missing-call", "fields": ["items..name"]}, "dot-separated"),
        ({"call_id": "missing-call", "fields": ["name"] * 21}, "up to 20"),
        ({"call_id": "missing-call", "max_items": 0}, "1 to 500"),
        ({"call_id": "missing-call", "max_items": 501}, "1 to 500"),
    ]
    async with mcp_session(clients) as client:
        for args, error in cases:
            out = await _call_tool(client, "call_result", args, token)
            assert error in out["error"]
        for wrong_type in (True, 2.5, "2"):
            invalid_type = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {
                "call_id": "missing-call", "max_items": wrong_type,
            }}, token)
            assert invalid_type.json()["result"]["isError"] is True
    events = await posthog_events("mcp_call_result_called")
    assert [event["properties"]["outcome"] for event in events] == ["invalid_params"] * len(cases)
    assert events[-2]["properties"]["max_items"] is None
    assert events[-1]["properties"]["max_items"] is None


async def test_call_result_wire_budget_keeps_outline_and_projection_metadata(clients, shadow, monkeypatch):
    from treg.mcp import _CHAT_RESULT_ENVELOPE_BYTES, MCP_RESULT_PAGE_CHARS

    source = json.dumps({"rows": [{"text": '\\"' * 35_000}, {"other": 1}]}, separators=(",", ":"))
    call_id = await _record_mcp_result(clients, monkeypatch, source)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        client.headers["User-Agent"] = "Claude-User"
        for args in ({}, {"fields": ["rows[].text", "absent"], "max_items": 1}):
            raw = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {
                "call_id": call_id, **args,
            }}, token)
            rpc = raw.json()
            out = mcp_text_result("call_result", rpc)
            assert len(json.dumps(rpc["result"], ensure_ascii=False, separators=(",", ":")).encode()) <= (
                _CHAT_RESULT_ENVELOPE_BYTES)
            size = len(out["result"]["response"]["body_text"])
            assert 0 < size < MCP_RESULT_PAGE_CHARS
            assert out["page"]["next_offset"] == size == out["result"]["response"]["next_offset"]
            if args:
                assert out["page"]["missing_fields"] == ["absent"]
                assert out["page"]["truncated_arrays"] == [{"path": "rows", "shown": 1, "total": 2}]
                assert "same fields and max_items" in out["page"]["note"]
            else:
                assert out["outline"]["root_type"] == "object"
                assert "Use the outline" in out["page"]["note"]


def test_call_result_fit_drops_outline_when_empty_body_still_exceeds_budget():
    from treg import mcp

    response = {"body_text": "x" * 300, "offset": 0, "total_chars": 500, "next_offset": 300}
    result = {"response": response, "request": None}
    out = {"page": mcp._result_page(result, "call-id", has_outline=True),
           "outline": {"entries": [{"path": "x" * 650}]}, "result": result}
    limit = mcp._RESULT_ENVELOPE_OVERHEAD + 944
    mcp._fit_result_page(out, "call-id", limit)
    assert mcp._call_result_wire_bytes(out) <= limit
    assert "outline" not in out and "Use the outline" not in out["page"]["note"]
    assert 0 < len(response["body_text"]) == out["page"]["next_offset"]


async def test_call_result_projection_schema():
    from treg import mcp

    team = {t.name: t for t in await mcp.mcp.list_tools()}
    assert {"fields", "max_items"} <= team["call_result"].input_schema["properties"].keys()
    assert team["call_result"].input_schema["properties"]["max_items"]["anyOf"] == [
        {"type": "integer"}, {"type": "null"},
    ]
    assert "outline" in team["call_result"].output_schema["properties"]


@pytest.mark.parametrize(("headers", "client_name", "expected"), [
    ({"User-Agent": "Claude-User"}, "", True),
    ({"User-Agent": "Claude-User/1.0"}, "", True),
    ({"User-Agent": "openai-mcp/1.0.0"}, "", True),
    ({"User-Agent": "undici"}, "openai-mcp", True),
    ({"User-Agent": "undici"}, "codex-mcp-client", False),
    ({"Origin": "https://claude.ai"}, "", True),
    ({}, "claude-ai", True),
    ({}, "claude\x00-ai", False),
    ({"User-Agent": "claude-code/2.1.330"}, "claude-code", False),
    ({"User-Agent": "Cursor"}, "cursor", False),
    ({"User-Agent": "codex-mcp-client/0.160.1"}, "", False),
    ({}, "", False),
])
def test_is_hosted_chat_client_matches_bare_claude_user_and_chat_connectors(headers, client_name, expected):
    from treg import mcp

    assert mcp._is_hosted_chat_client(headers, client_name) is expected


def test_client_name_outside_request_context_returns_empty():
    from mcp.server.mcpserver import Context

    from treg import mcp

    assert mcp._client_name(Context(mcp_server=mcp.mcp)) == ""


def test_fit_recent_calls_trims_oldest_entries_to_fit_envelope_budget():
    from treg import mcp

    out = {
        "team": "example",
        "calls": [
            {"call_id": f"c{i}", "endpoint_id": "crawl4ai.web.scrape", "async_task": {"note": "x" * 25_000}}
            for i in range(10)
        ],
    }
    assert mcp._call_result_wire_bytes(out) > mcp._CHAT_RESULT_ENVELOPE_BYTES
    mcp._fit_recent_calls(out, mcp._CHAT_RESULT_ENVELOPE_BYTES)
    assert mcp._call_result_wire_bytes(out) <= mcp._CHAT_RESULT_ENVELOPE_BYTES
    assert 0 < len(out["calls"]) < 10
    assert out["calls"][0]["call_id"] == "c0"
    assert "pass a smaller limit" in out["detail"]


def test_the_call_receipt_names_the_route_variant_that_ordered_the_call():
    import httpx

    from treg import mcp

    from types import SimpleNamespace

    def receipt(headers):
        reply = SimpleNamespace(response=httpx.Response(200, headers=headers), outcome={})
        return mcp._call_receipt("treg.people.email.find", reply)
    assert receipt({"X-Treg-Route-Variant": "flash"})["route_variant"] == "flash"
    assert receipt({"X-Treg-Route-Variant": "pro"})["route_variant"] == "pro"
    assert "route_variant" not in receipt({})


def test_apply_charge_receipt_preserves_incurred_cost_on_routed_pending():
    import httpx

    from treg import mcp

    routed_with_incurred = httpx.Response(202, headers={
        "X-Treg-Route-Outcome": "pending",
        "X-Treg-Cost-Micro": "500",
        "X-Treg-Reserved-Micro": "2500",
    })
    out: dict = {}
    mcp._apply_charge_receipt(out, routed_with_incurred)
    assert out == {"cost_usd": 0.0005, "reserved_usd": 0.0025}


async def test_call_idempotency_key_rides_the_call_request(monkeypatch):
    import httpx

    from treg import mcp

    seen = stub_mcp_calls(monkeypatch, lambda request: httpx.Response(200, json={"ok": True}))

    async def org(_client):
        return 1, "example", None

    monkeypatch.setattr(mcp, "_resolve_org", org)
    ctx = type("Ctx", (), {"headers": {"authorization": "Bearer test"}})()
    await mcp.call("tomba.people.email.find", params={"domain": "example.com"}, idempotency_key="k1", ctx=ctx)
    assert seen[0].request.headers["Idempotency-Key"] == "k1"
