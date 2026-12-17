"""The team call text experiment at the MCP transport boundary."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from mcp.server import MCPServer
from pydantic_core import to_json

from conftest import OUTPUT_AA, stub_mcp_calls
from test_archive import EP
from test_cli_discovery_analytics import CLI
from test_mcp_catalog_get_analytics import CHILD_ID, _get, _tool
from test_mcp_directory import _rpc, paired_mcp_session
from treg import mcp
from treg.config import get_settings


def _config(compact=100, *, enabled=True):
    return json.dumps({"mcp_call_text": {"arms": {"control": 100 - compact, "compact": compact},
                                         "salt": "call-text", "enabled": enabled}})


@pytest.fixture
def plain_server():
    server = MCPServer(name="plain")
    server.add_tool(mcp.call, structured_output=True)
    return server


async def _call(client, token, **args):
    return await _rpc(client, "tools/call", {"name": "call", "arguments": {"endpoint_id": EP, **args}},
                      token, path="/mcp/")


async def _listed_call(client, token):
    response = await _rpc(client, "tools/list", token=token, path="/mcp/")
    return next(t for t in response.json()["result"]["tools"] if t["name"] == "call")


async def test_call_schemas_match_the_plain_function_in_every_arm(monkeypatch, plain_server):
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_prior_review_rate", 1)
    monkeypatch.setattr(settings, "mcp_call_projection_rate", 1)
    async with paired_mcp_session() as client:
        with monkeypatch.context() as patch:
            patch.setattr(mcp.mcp, "list_tools", plain_server.list_tools)
            plain = await _listed_call(client, "opaque-test-token")
        for config in ("", _config(0), _config()):
            monkeypatch.setattr(settings, "output_experiments", config)
            tool = await _listed_call(client, "opaque-test-token")
            assert tool["inputSchema"]["title"] == "callArguments"
            assert "ctx" not in tool["inputSchema"]["properties"]
            assert to_json(tool["inputSchema"]) == to_json(plain["inputSchema"])
            assert to_json(tool["outputSchema"]) == to_json(plain["outputSchema"])


@pytest.mark.parametrize("project", [False, True])
async def test_only_compact_text_differs_from_the_plain_sdk_wire(clients, monkeypatch, plain_server, project):
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_call_projection_rate", int(project))
    token = clients.headers["X-Treg-Token"]
    body = {"items": [{"name": "雪 café", "score": 1.9e-8, "tags": [None, True]}, {"name": "茶"}]}
    response = httpx.Response(200, json=body, headers={
        "X-Treg-Call-Id": "call-text", "X-Treg-Hint": "review", "X-Treg-Cost-Micro": "1500",
    })
    stub_mcp_calls(monkeypatch, lambda _: response)
    args = {"response_fields": ["items[].name", "items[].score"]} if project else {}
    async with paired_mcp_session() as client:
        with monkeypatch.context() as patch:
            patch.setattr(mcp.mcp, "call_tool", plain_server.call_tool)
            original = await _call(client, token, **args)
        for config in ("", _config(0), _config(enabled=False), OUTPUT_AA):
            monkeypatch.setattr(settings, "output_experiments", config)
            assert (await _call(client, token, **args)).content == original.content
        monkeypatch.setattr(settings, "output_experiments", _config())
        schema = (await _listed_call(client, token))["outputSchema"]
        compact = await _call(client, token, **args)

    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    out = await mcp.call(EP, ctx=ctx, **args)
    assert isinstance(out, dict) and list(out)[-1] == "body"
    assert out["call_id"] == "call-text" and out["cost_usd"] == 0.0015 and out["hint"]
    pretty = original.json()["result"]["content"][0]["text"]
    assert pretty == to_json(out, indent=2, fallback=str).decode() and "\n  " in pretty
    result = compact.json()["result"]
    text = result["content"][0]["text"]
    assert not result["isError"] and json.loads(text) == out
    assert text == to_json(out, fallback=str).decode() and "\n" not in text and "雪 café" in text
    assert len(text.encode()) < len(pretty.encode())
    assert compact.content == original.content.replace(to_json(pretty), to_json(text), 1)
    structured = result["structuredContent"]
    jsonschema.validate(structured, {**schema, "additionalProperties": False})
    assert structured["error"] is None and "error" not in out
    assert list(structured)[-1] == "body" and structured["body"] == out["body"]
    if project:
        assert structured["projection"] == out["projection"] == {"applied": True, "full_bytes": len(response.content)}
        assert "tags" not in out["body"]["items"][0]
    else:
        assert "projection" not in structured and "projection" not in out and out["body"] == body


@pytest.mark.parametrize("case", ["null", "payment", "refusal", "hidden"])
async def test_call_text_preserves_nulls_errors_and_refusals(clients, monkeypatch, case):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 0)
    response = (httpx.Response(402, headers={"X-Treg-Error": "1"}, json={"detail": {"error": "insufficient_balance"}})
                if case == "payment" else httpx.Response(200, content=b"null"))
    seen = stub_mcp_calls(monkeypatch, lambda _: response)
    args = {"refusal": {"max_cost_usd": -1}, "hidden": {"response_fields": ["id"]}}.get(case, {})
    async with paired_mcp_session() as client:
        monkeypatch.setattr(get_settings(), "output_experiments", "")
        control = await _call(client, token, **args)
        monkeypatch.setattr(get_settings(), "output_experiments", _config())
        compact = await _call(client, token, **args)
    result = compact.json()["result"]
    assert result["isError"] is (case == "hidden")
    assert len(seen) == (0 if case in ("hidden", "refusal") else 2)
    if case == "hidden":
        assert compact.content == control.content
        assert "does not take 'response_fields'" in result["structuredContent"]["error"]
        return
    text = result["content"][0]["text"]
    out = json.loads(text)
    assert text == to_json(out).decode()
    assert out == json.loads(control.json()["result"]["content"][0]["text"])
    assert to_json(result["structuredContent"]) == to_json(control.json()["result"]["structuredContent"])
    if case == "null":
        assert out["body"] is None
    elif case == "payment":
        assert out["status"] == 402 and out["whose_error"] == "treg" and out["hint"]
    else:
        assert "max_cost_usd" in out["error"] and "body" not in out


async def test_compact_text_escapes_a_lone_surrogate_in_plain_text(clients, monkeypatch):
    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, content=b"cut\\ud835", headers={
        "Content-Type": "text/plain; charset=unicode-escape", "X-Treg-Call-Id": "call-cut",
    }))
    async with paired_mcp_session() as client:
        reply = await _call(client, clients.headers["X-Treg-Token"])
    result = reply.json()["result"]
    text = result["content"][0]["text"]
    assert not result["isError"] and '"body":"cut\\ud835"' in text
    assert json.loads(text)["body"] == "cut\ud835"
    assert result["structuredContent"]["body"] == "cut\ufffd"
    assert result["structuredContent"]["call_id"] == "call-cut"


@pytest.mark.parametrize("path,name,args", [
    ("/mcp/v2/", "catalog_call_read", {"endpoint_id": EP}),
    ("/mcp/v2/", "catalog_call_write", {"endpoint_id": "exa.web.search.deep", "body": {}}),
    ("/mcp/", "call_media", {"endpoint_id": "fishaudio.tts.s2-1-pro", "body": {}}),
])
async def test_call_text_leaves_other_tools_byte_identical(clients, monkeypatch, path, name, args):
    token = clients.headers["X-Treg-Token"]
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={"items": [{"name": "雪"}]}))
    async with paired_mcp_session() as client:
        async def send(config):
            monkeypatch.setattr(get_settings(), "output_experiments", config)
            reply = await _rpc(client, "tools/call", {"name": name, "arguments": args}, token, path=path)
            assert reply.json()["result"]["structuredContent"]["status"] == 200
            return reply.content

        assert await send("") == await send(_config())


@pytest.mark.parametrize("compact,arm", [(0, "control"), (100, "compact")])
async def test_only_team_events_carry_call_text_without_enrolling_lists(
    clients, posthog_events, monkeypatch, compact, arm,
):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 0)
    monkeypatch.setattr(get_settings(), "output_experiments", _config(compact))
    headers = CLI | {"X-Treg-View": "1"}
    assert (await clients.get("/catalog/search", params={"q": CHILD_ID}, headers=headers)).is_success
    assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=headers)).is_success
    async with paired_mcp_session() as client:
        await _listed_call(client, token)
        for path in ("/mcp/", "/mcp/v2/"):
            await _tool(client, path, token, "catalog_search", {"query": CHILD_ID})
            await _get(client, token, CHILD_ID, path=path)
        await _call(client, token, max_cost_usd=-1)
    assert not await posthog_events("mcp_tools_list_served")
    refusal, = await posthog_events("mcp_call_refused")
    assert refusal["properties"]["exp_mcp_call_text"] == arm
    for event in ("catalog_search_called", "catalog_get_called"):
        props = [e["properties"] for e in await posthog_events(event)]
        assert sorted(p["source"] for p in props) == ["claude-connector", "cli", "mcp"]
        assert [p["exp_mcp_call_text"] for p in props if p["source"] == "mcp"] == [arm]
        assert all("exp_mcp_call_text" not in p for p in props if p["source"] != "mcp")


@pytest.mark.parametrize("raw_body", [b'{"items":[{"id":null},{"id":1}]}', b"null"])
async def test_compact_text_and_omit_nulls_compose_orthogonally(clients, monkeypatch, raw_body):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 0)
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps({
        "mcp_call_text": {"arms": {"control": 0, "compact": 100}, "salt": "call-text", "enabled": True},
        "mcp_call_nulls": {"arms": {"control": 0, "omit": 100}, "salt": "call-nulls", "enabled": True},
    }))
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, content=raw_body, headers={
        "Content-Type": "application/json", "X-Treg-Cost-Micro": "0",
    }))
    async with paired_mcp_session() as client:
        schema = (await _listed_call(client, token))["outputSchema"]
        reply = await _call(client, token)
    result = reply.json()["result"]
    text = result["content"][0]["text"]
    structured = result["structuredContent"]
    assert "\n" not in text and text == to_json(json.loads(text)).decode()
    assert structured == json.loads(text)
    assert list(structured)[-1] == "body"
    assert all(v is not None for k, v in structured.items() if k != "body")
    jsonschema.validate(structured, {**schema, "additionalProperties": False})
