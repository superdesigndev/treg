"""Team MCP lists compact schemas without changing SDK validation or tool visibility."""
from __future__ import annotations

import json
from types import SimpleNamespace

import jsonschema
import pytest
from mcp.types import ListToolsResult

from conftest import OUTPUT_AA
from test_mcp import _register_echo
from test_mcp_directory import _rpc, paired_mcp_session
from treg import mcp
from treg.application import discovery_events, output_experiments
from treg.config import get_settings


def _remove_title(node):
    if isinstance(node.get("title"), str):
        del node["title"]
    return node


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
@pytest.mark.parametrize("prior,openai,hub", [
    (0, False, False), (1, False, False), (1, True, False), (1, False, True),
])
async def test_list_strips_schema_titles_and_respects_visibility(monkeypatch, path, prior, openai, hub):
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_prior_review_rate", prior)
    monkeypatch.setattr(settings, "hub_enabled", hub)
    monkeypatch.setattr(settings, "hub_teams", "")
    monkeypatch.setattr(settings, "hub_users", "")
    headers = {"User-Agent": "openai-mcp/1" if openai else "test"}
    async with paired_mcp_session() as client:
        reply = await _rpc(client, "tools/list", token="opaque-test-token", path=path, extra_headers=headers)
    tools = {t["name"]: t for t in reply.json()["result"]["tools"]}
    assert len(tools) == (16 if hub else 11 if openai else 13)
    assert tools.keys() & {"review", "mark"} == (set() if openai else {"review", "mark"})
    assert tools.keys() & mcp._HUB_TOOL_NAMES == (mcp._HUB_TOOL_NAMES if hub else set())
    call = tools["call"]
    assert ("prior" in call["inputSchema"]["properties"]) is (bool(prior) and not openai)
    assert "response_fields" in call["inputSchema"]["properties"]
    assert "projection" in call["outputSchema"]["properties"]
    for tool in tools.values():
        for field in ("inputSchema", "outputSchema"):
            schema = tool[field]
            assert json.loads(json.dumps(schema), object_hook=_remove_title) == schema
            jsonschema.Draft202012Validator.check_schema(schema)


def test_strip_only_visits_schema_nodes():
    maps = ("properties", "patternProperties", "dependentSchemas", "$defs", "definitions")
    data = {"title": "business value"}
    schema = {
        "title": "Foo", "type": "object", "required": ["title"],
        **{key: {"title": {"type": "string", "title": "Title"}} for key in maps},
        "additionalProperties": {"anyOf": [{"title": "List", "items": {"title": "Item", "type": "integer"}}, False]},
        "default": data, "const": data, "examples": [data], "enum": [data],
    }
    before = json.dumps(schema)
    assert mcp._strip_schema_titles(schema) == {
        "type": "object", "required": ["title"],
        **{key: {"title": {"type": "string"}} for key in maps},
        "additionalProperties": {"anyOf": [{"items": {"type": "integer"}}, False]},
        "default": data, "const": data, "examples": [data], "enum": [data],
    }
    assert json.dumps(schema) == before
    assert mcp._strip_schema_titles({"title": False}) == {"title": False}


@pytest.mark.parametrize("wire", [False, True])
async def test_gate_preserves_registered_schemas_without_dealing_arms(monkeypatch, wire):
    monkeypatch.setattr(output_experiments, "arms", lambda _: pytest.fail("unexpected deal"))
    original = ListToolsResult(tools=await mcp.mcp.list_tools())
    before = original.model_dump(mode="json", by_alias=True)
    shared = original.model_dump(mode="json", by_alias=True) if wire else original

    async def next_handler(ctx):
        return shared

    gate = mcp._LeanSchemaGate()
    ctx = SimpleNamespace(method="tools/list")
    shown = await gate(ctx, next_handler)
    expected = json.loads(json.dumps(before))
    for tool in expected["tools"]:
        for field in ("inputSchema", "outputSchema"):
            tool[field] = json.loads(json.dumps(tool[field]), object_hook=_remove_title)
    assert expected != before
    assert (shown if wire else shown.model_dump(mode="json", by_alias=True)) == expected
    assert (shared if wire else shared.model_dump(mode="json", by_alias=True)) == before
    ctx.method = "tools/call"
    assert await gate(ctx, next_handler) is shared


async def test_stripped_schemas_validate_real_team_requests_and_replies(clients, monkeypatch):
    token = await _register_echo(clients)
    monkeypatch.setattr(get_settings(), "mcp_prior_review_rate", 1)
    monkeypatch.setattr(get_settings(), "hub_enabled", False)
    arguments = {
        "catalog_search": {"query": "backlinks"},
        "catalog_get": {"endpoint_id": "exa.web.search.deep"},
        "catalog_request": {"capability": "find backlinks"},
        "feedback": {"category": "other", "message": "Check the request format."},
        "review": {"call_id": "missing", "usefulness": "not_sure"},
        "mark": {"call_id": "missing", "basis": "impression", "items": [{"verdict": "wrong"}]},
        "call": {"endpoint_id": "echo/items", "body": [{"title": "book"}]},
        "call_media": {"endpoint_id": "echo/items", "body": {}},
        "resources_list": {}, "call_result": {}, "task_status": {"call_id": "missing"},
        "balance": {}, "my_tools": {},
    }
    async with paired_mcp_session() as client:
        listed = await _rpc(client, "tools/list", token=token, path="/mcp/")
        tools = {t["name"]: t for t in listed.json()["result"]["tools"]}
        assert tools.keys() == arguments.keys()
        for name, args in arguments.items():
            jsonschema.validate(args, tools[name]["inputSchema"])
            reply = await _rpc(client, "tools/call", {"name": name, "arguments": args}, token, path="/mcp/")
            content = reply.json()["result"]["structuredContent"]
            jsonschema.validate(content, tools[name]["outputSchema"])
            if name == "call":
                assert content["status"] == 200


async def test_team_events_share_the_deal_without_exposing_the_bearer(monkeypatch, posthog_events):
    token = "opaque-test-token"
    props = {"tool": "balance", "outcome": "ok"}
    event = "mcp_balance_called"
    monkeypatch.setattr(get_settings(), "output_experiments", OUTPUT_AA)
    mcp._capture_mcp_event(event, token, props)
    mcp._capture_mcp_event(event, "", props)
    mcp._capture_mcp_event(event, token, props, source="claude-connector")
    events = await posthog_events(event)
    assert token not in json.dumps(events)
    assert [{k: v for k, v in e["properties"].items() if k.startswith("exp_")} for e in events] == [
        {"exp_aa": output_experiments.arms(token)["aa"]}, {}, {},
    ]


@pytest.mark.parametrize("source", ["mcp", "claude-connector", "cli"])
def test_only_team_mcp_discovery_includes_mcp_factors(source):
    arms = {"aa": "a", "mcp_get_siblings": "cap_10", "mcp_media_lift": "lift"}
    asker = discovery_events.Asker(source, "token", None, arms=arms)
    assert {k: v for k, v in asker.properties().items() if k.startswith("exp_")} == (
        output_experiments.properties(arms) if source == "mcp" else {"exp_aa": "a"})
