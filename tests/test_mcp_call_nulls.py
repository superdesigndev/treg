"""Optional null metadata on the team MCP call result, after SDK validation."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from mcp.types import CallToolResult

from conftest import OUTPUT_AA, stub_mcp_calls
from test_archive import EP, platform_on as platform_on
from test_cli_discovery_analytics import CLI
from test_mcp import _assert_balance_refusal
from test_mcp_catalog_get_analytics import CHILD_ID, _get
from test_mcp_directory import _rpc, paired_mcp_session
from treg import mcp
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import Org


def _config(omit=True, *, enabled=True):
    return json.dumps({"mcp_call_nulls": {
        "arms": {"control": 0 if omit else 100, "omit": 100 if omit else 0},
        "salt": "nulls", "enabled": enabled,
    }})


def _validate(content, listing):
    schema = next(t["outputSchema"] for t in listing.json()["result"]["tools"] if t["name"] == "call")
    jsonschema.validate(content, schema)
    jsonschema.validate(content, {**schema, "additionalProperties": False})
    assert list(content)[-1] == "body"


@pytest.mark.parametrize("projection,select", [(False, False), (True, False), (True, True)])
async def test_only_optional_null_metadata_changes_on_the_wire(clients, monkeypatch, projection, select):
    token = clients.headers["X-Treg-Token"]
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_call_projection_rate", int(projection))
    body = {"items": [{"id": None}, None, {"id": 0}], "detail": None}
    response = httpx.Response(200, json=body, headers={"X-Treg-Cost-Micro": "0"})
    stub_mcp_calls(monkeypatch, lambda _: response)
    args = {"endpoint_id": EP}
    if select:
        args["response_fields"] = ["items"]
    async with paired_mcp_session() as client:
        async def send(config):
            monkeypatch.setattr(settings, "output_experiments", config)
            return await _rpc(client, "tools/call", {"name": "call", "arguments": args}, token, path="/mcp/")

        off = await send("")
        listing = await _rpc(client, "tools/list", token=token, path="/mcp/")
        padded = off.json()["result"]["structuredContent"]
        assert padded["error"] is padded["detail"] is None
        assert ("projection" in padded) is projection
        _validate(padded, listing)
        for config in (OUTPUT_AA, _config(omit=False), _config(enabled=False)):
            assert (await send(config)).content == off.content

        result = (await send(_config())).json()["result"]
        assert (await _rpc(client, "tools/list", token=token, path="/mcp/")).content == listing.content
    content = result["structuredContent"]
    _validate(content, listing)
    expected = {k: v for k, v in padded.items() if v is not None}
    assert result == {**off.json()["result"], "structuredContent": expected}
    assert content == json.loads(result["content"][0]["text"])
    assert content["status"] == 200 and content["cost_usd"] == 0
    assert content["body"] == ({"items": body["items"]} if select else body)
    if select:
        assert content["projection"] == {"applied": True, "full_bytes": len(response.content)}
    else:
        assert "projection" not in content


async def test_json_null_is_a_body(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    response = httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"})
    stub_mcp_calls(monkeypatch, lambda _: response)
    async with paired_mcp_session() as client:
        listed = await _rpc(client, "tools/list", token=token, path="/mcp/")
        reply = await _rpc(client, "tools/call", {"name": "call", "arguments": {"endpoint_id": EP}},
                           token, path="/mcp/")
    content = reply.json()["result"]["structuredContent"]
    assert content == {"status": 200, "endpoint_id": EP, "body": None}
    _validate(content, listed)


async def test_balance_refusal_keeps_the_diagnosis_without_sdk_padding(clients, platform_on, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.balance_micro = 0
        await db.commit()

    params = {"name": "call", "arguments": {"endpoint_id": EP, "params": {"aweme_id": "7"}}}
    async with paired_mcp_session() as client:
        monkeypatch.setattr(get_settings(), "output_experiments", _config(omit=False))
        control = await _rpc(client, "tools/call", params, token, path="/mcp/")
        monkeypatch.setattr(get_settings(), "output_experiments", _config())
        treated = await _rpc(client, "tools/call", params, token, path="/mcp/")
        listed = await _rpc(client, "tools/list", token=token, path="/mcp/")

    padded = control.json()["result"]["structuredContent"]
    assert padded["error"] is padded["detail"] is None
    result = treated.json()["result"]
    content = result["structuredContent"]
    _validate(content, listed)
    _assert_balance_refusal(content)
    assert content == json.loads(result["content"][0]["text"])
    assert not {"error", "detail"} & content.keys()
    for key in ("status", "endpoint_id", "whose_error", "hint", "body"):
        assert content[key] == padded[key]
    assert len(control.content) - len(treated.content) > 250


@pytest.mark.parametrize("wire", [False, True])
async def test_gate_copies_only_the_envelope_and_preserves_required_and_falsy_values(monkeypatch, wire):
    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 0)
    monkeypatch.setattr(mcp.TeamCallOut, "__required_keys__", frozenset({"detail"}))
    keep = {"body": {"error": None}, "detail": None, "cost_usd": 0, "replayed": False, "hint": "",
            "did_you_mean": [], "compare": {}, "async_task": {"value": [None]}}
    original = {**keep, "error": None, "projection": {"applied": True}}
    shared = ({"structuredContent": original} if wire else CallToolResult(content=[], structured_content=original))
    ctx = SimpleNamespace(method="tools/call", params={"name": "call"}, request=SimpleNamespace(headers={}))

    async def called(_):
        return shared

    gate = mcp._CallSchemaGate()
    for auth, omit in (("", False), ("Bearer  ", False), ("Basic opaque", False), ("  bEaReR   opaque  ", True)):
        ctx.request.headers["Authorization"] = auth
        result = await gate(ctx, called)
        content = result["structuredContent"] if wire else result.structured_content
        assert content == (keep if omit else {**keep, "error": None})
        source = shared["structuredContent"] if wire else shared.structured_content
        assert source == {**keep, "error": None, "projection": {"applied": True}}
        assert content["body"] is source["body"] and content["async_task"] is source["async_task"]


async def test_other_team_tools_bypass_call_filtering(monkeypatch):
    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    shared = {"structuredContent": {"error": None, "detail": None}}

    async def called(_):
        return shared

    for name in ("call_media", "task_status", "call_result"):
        ctx = SimpleNamespace(method="tools/call", params={"name": name},
                              request=SimpleNamespace(headers={"authorization": "Bearer opaque"}))
        assert await mcp._CallSchemaGate()(ctx, called) is shared
    assert shared["structuredContent"] == {"error": None, "detail": None}


@pytest.mark.parametrize("tool,endpoint", [
    ("catalog_call_read", EP), ("catalog_call_write", "exa.web.search.deep"),
])
async def test_directory_calls_keep_identical_bytes(clients, monkeypatch, tool, endpoint):
    token = clients.headers["X-Treg-Token"]
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={"value": None}))
    params = {"name": tool, "arguments": {"endpoint_id": endpoint}}
    async with paired_mcp_session() as client:
        monkeypatch.setattr(get_settings(), "output_experiments", "")
        before = await _rpc(client, "tools/call", params, token, path="/mcp/v2/")
        monkeypatch.setattr(get_settings(), "output_experiments", _config())
        after = await _rpc(client, "tools/call", params, token, path="/mcp/v2/")
    assert before.content == after.content
    content = after.json()["result"]["structuredContent"]
    assert content["status"] == 200 and content["body"] == {"value": None} and content["error"] is None


@pytest.mark.parametrize("arm", ["control", "omit"])
async def test_only_team_events_carry_the_assignment(clients, monkeypatch, posthog_events, arm):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "output_experiments", _config(omit=arm == "omit"))
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 1)
    assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=CLI | {"X-Treg-View": "1"})).is_success
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            await _get(client, token, CHILD_ID, path=path)
            await _rpc(client, "tools/list", token=token, path=path)
        await _rpc(client, "tools/call", {"name": "call", "arguments": {"unknown": 1}}, token, path="/mcp/")

    discovery = {e["properties"]["source"]: e["properties"] for e in await posthog_events("catalog_get_called")}
    assert discovery.keys() == {"cli", "mcp", "claude-connector"}
    for source in ("cli", "claude-connector"):
        assert "exp_mcp_call_nulls" not in discovery[source]
    assert discovery["mcp"]["exp_mcp_call_nulls"] == arm
    for event in ("mcp_tools_list_served", "mcp_call_refused"):
        captured, = await posthog_events(event)
        assert captured["properties"]["exp_mcp_call_nulls"] == arm
