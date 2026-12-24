"""Compact JSON text at the team MCP transport boundary."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from mcp.server import MCPServer
from pydantic_core import to_json
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from conftest import OUTPUT_AA, stub_mcp_calls
from test_archive import EP
from test_mcp_catalog_get_analytics import CHILD_ID
from test_mcp_directory import _rpc, paired_mcp_session
from treg import mcp
from treg.application import output_experiments
from treg.config import get_settings


def test_call_text_is_unconditional():
    assert "mcp_call_text" not in output_experiments.FACTORS


@pytest.fixture
def plain_server():
    server = MCPServer(name="plain")
    for tool in (mcp.call, mcp.catalog_search, mcp.catalog_get):
        server.add_tool(tool, structured_output=True)
    return server


async def _call(client, token, **args):
    return await _rpc(client, "tools/call", {"name": "call", "arguments": {"endpoint_id": EP, **args}},
                      token, path="/mcp/")


async def _listed(client, token):
    response = await _rpc(client, "tools/list", token=token, path="/mcp/")
    return {t["name"]: t for t in response.json()["result"]["tools"]}


async def test_schemas_match_the_plain_functions(monkeypatch, plain_server):
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_prior_review_rate", 1)
    monkeypatch.setattr(settings, "mcp_call_projection_rate", 1)
    async with paired_mcp_session() as client:
        with monkeypatch.context() as patch:
            patch.setattr(mcp.mcp, "list_tools", plain_server.list_tools)
            plain = await _listed(client, "opaque-test-token")
        listed = await _listed(client, "opaque-test-token")
    assert plain.keys() == {"call", "catalog_search", "catalog_get"}
    for name, expected in plain.items():
        tool = listed[name]
        assert tool["inputSchema"]["title"] == f"{name}Arguments"
        assert "ctx" not in tool["inputSchema"]["properties"]
        assert to_json(tool["inputSchema"]) == to_json(expected["inputSchema"])
        assert to_json(tool["outputSchema"]) == to_json(expected["outputSchema"])


def _check_compact(result, schema, *, omit_null=()):
    text = result["content"][0]["text"]
    out = json.loads(text)
    assert not result["isError"] and "\n" not in text and text == to_json(out).decode()
    structured = result["structuredContent"]
    expected = {k: v for k, v in (dict.fromkeys(schema["properties"]) | out).items()
                if k not in omit_null or v is not None}
    assert structured == expected
    jsonschema.validate(structured, {**schema, "additionalProperties": False})
    return out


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
        schema = (await _listed(client, token))["call"]["outputSchema"]
        compact = await _call(client, token, **args)

    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    out = await mcp.call(EP, ctx=ctx, **args)
    assert isinstance(out, dict) and list(out)[-1] == "body"
    assert out["call_id"] == "call-text" and out["cost_usd"] == 0.0015 and out["hint"]
    pretty = original.json()["result"]["content"][0]["text"]
    assert pretty == to_json(out, indent=2, fallback=str).decode() and "\n  " in pretty
    result = compact.json()["result"]
    text = result["content"][0]["text"]
    assert _check_compact(result, schema, omit_null=("downloads",)) == out
    assert "雪 café" in text
    assert len(text.encode()) < len(pretty.encode())
    assert compact.content == original.content.replace(to_json(pretty), to_json(text), 1)
    structured = result["structuredContent"]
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
        schema = (await _listed(client, token))["call"]["outputSchema"]
        reply = await _call(client, token, **args)
    result = reply.json()["result"]
    assert result["isError"] is (case == "hidden")
    assert len(seen) == (0 if case in ("hidden", "refusal") else 1)
    if case == "hidden":
        assert "does not take 'response_fields'" in result["structuredContent"]["error"]
        return
    out = _check_compact(result, schema, omit_null=("downloads",))
    if case == "null":
        assert out["body"] is None
    elif case == "payment":
        assert out["status"] == 402 and out["whose_error"] == "treg" and out["hint"]
    else:
        assert "max_cost_usd" in out["error"] and "body" not in out


async def test_compact_text_escapes_a_lone_surrogate_in_plain_text(clients, monkeypatch):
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


@pytest.mark.parametrize("name,arguments,field", [
    ("catalog_search", {"query": "find work email", "limit": 2}, "results"),
    ("catalog_get", {"endpoint_id": CHILD_ID}, "endpoint"),
    ("catalog_search", {"query": "", "sort": "invalid"}, "error"),
    ("catalog_get", {"endpoint_id": "no.such.endpoint"}, "error"),
])
@pytest.mark.parametrize("path,config", [("/mcp/", ""), ("/mcp/v2/", OUTPUT_AA)])
async def test_catalog_text_and_response_bytes(
    clients, monkeypatch, posthog_events, name, arguments, field, path, config,
):
    monkeypatch.setattr(get_settings(), "output_experiments", config)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        schema = (await _listed(client, token))[name]["outputSchema"]
        reply = await _rpc(client, "tools/call", {"name": name, "arguments": arguments}, token, path=path)
    result = reply.json()["result"]
    out = _check_compact(result, schema, omit_null=("siblings_total",) if name == "catalog_get" else ())
    assert out[field]
    event, = await posthog_events(f"{name}_called")
    assert event["properties"]["response_bytes"] == len(result["content"][0]["text"].encode())


@pytest.mark.parametrize("name", ["catalog_search", "catalog_get"])
async def test_catalog_surrogate_fallback_preserves_the_event(clients, monkeypatch, posthog_events, name):
    async def search(*args, **kwargs):
        return {"error": "invalid_option", "detail": "cut\ud835"}

    async def get(*args, **kwargs):
        return 400, {"detail": "cut\ud835"}

    monkeypatch.setattr(mcp, "_catalog_search_impl", search)
    monkeypatch.setattr(mcp, "_endpoint_answer", get)
    args = {"query": ""} if name == "catalog_search" else {"endpoint_id": CHILD_ID}
    async with paired_mcp_session() as client:
        reply = await _rpc(client, "tools/call", {"name": name, "arguments": args},
                           clients.headers["X-Treg-Token"], path="/mcp/")
    result = reply.json()["result"]
    text = result["content"][0]["text"]
    assert not result["isError"] and '"detail":"cut\\ud835"' in text
    assert result["structuredContent"]["detail"] == "cut\ufffd"
    event, = await posthog_events(f"{name}_called")
    assert event["properties"]["response_bytes"] == len(text.encode())


async def test_catalog_search_preserves_an_explicit_db_error(clients, monkeypatch):
    async def busy(*args, **kwargs):
        raise PoolTimeoutError("busy")

    monkeypatch.setattr(mcp, "_catalog_search_impl", busy)
    async with paired_mcp_session() as client:
        reply = await _rpc(client, "tools/call", {"name": "catalog_search", "arguments": {"query": "email"}},
                           clients.headers["X-Treg-Token"], path="/mcp/")
    result = reply.json()["result"]
    assert result["isError"] and result["structuredContent"]["status"] == 503
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
