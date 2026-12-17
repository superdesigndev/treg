"""The team MCP tool-list experiments, as seen by the caller and the event queue."""
from __future__ import annotations

import json
from types import SimpleNamespace

import jsonschema
import pytest
from mcp.types import ListToolsResult

from conftest import OUTPUT_AA
from test_mcp import _register_echo
from test_mcp_directory import _rpc, paired_mcp_session
from treg import analytics, mcp
from treg.application import discovery_events, output_experiments
from treg.config import get_settings
from treg.domain.identity import session


def _config(*, lean=False, strip=False, enabled=True):
    return json.dumps({
        "mcp_call_desc": {"arms": {"control": 0 if lean else 100, "lean": 100 if lean else 0},
                          "salt": "description", "enabled": enabled},
        "mcp_schema_titles": {"arms": {"control": 0 if strip else 100, "strip": 100 if strip else 0},
                              "salt": "titles", "enabled": enabled},
    })


def _input_bytes(tools):
    return sum(len(json.dumps(tool["inputSchema"], ensure_ascii=False, separators=(",", ":")).encode())
               for tool in tools)


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_control_and_directory_lists_are_byte_identical(monkeypatch, posthog_events, path):
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 0)
    async with paired_mcp_session() as client:
        async def listing(config):
            monkeypatch.setattr(get_settings(), "output_experiments", config)
            reply = await _rpc(client, "tools/list", token="opaque-test-token", path=path)
            assert reply.json()["result"]["tools"]
            return reply.content

        before = await listing("")
        treated = await listing(_config(lean=True, strip=True))
        assert (treated == before) is (path == "/mcp/v2/")
        for config in ("", OUTPUT_AA, _config(), _config(lean=True, strip=True, enabled=False)):
            assert await listing(config) == before
    events = await posthog_events("mcp_tools_list_served")
    props = [event["properties"] for event in events]
    assert [(p["exp_mcp_call_desc"], p["exp_mcp_schema_titles"]) for p in props] == (
        [("lean", "strip"), ("control", "control")] if path == "/mcp/" else [])
    assert all(p["projection_arm"] is None and p["response_fields_exposed"] is False for p in props)


@pytest.mark.parametrize("factor", ["mcp_call_desc", "mcp_schema_titles"])
async def test_either_list_factor_records_the_served_schema_even_in_control(monkeypatch, posthog_events, factor):
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps({factor: json.loads(_config())[factor]}))
    monkeypatch.setattr(get_settings(), "mcp_call_projection_rate", 0)
    original = ListToolsResult(tools=await mcp.mcp.list_tools())

    async def listed(ctx):
        return original

    gate = mcp._LeanSchemaGate()
    for auth in ("", "Bearer  ", "BEARER  ", "Basic opaque", "Bearer opaque-test-token"):
        ctx = SimpleNamespace(method="tools/list", request=SimpleNamespace(
            headers={"Authorization": auth, "User-Agent": "test-client"}))
        assert await gate(ctx, listed) is original
    event, = await posthog_events("mcp_tools_list_served")
    p = event["properties"]
    assert {k: v for k, v in p.items() if k.startswith("exp_")} == {f"exp_{factor}": "control"}
    assert p["mcp_user_agent"] == "test-client" and p["tool_count"] == len(original.tools)
    assert p["projection_arm"] is None and p["response_fields_exposed"] is True


async def test_capture_failure_preserves_the_shaped_list(monkeypatch, posthog_events):
    monkeypatch.setattr(get_settings(), "output_experiments", _config(lean=True, strip=True))
    attempts = []

    def fail(event, *args, **kwargs):
        attempts.append(event)
        raise RuntimeError("capture failed")

    monkeypatch.setattr(mcp, "_capture_mcp_event", fail)
    async with paired_mcp_session() as client:
        response = await _rpc(client, "tools/list", token="opaque-test-token", path="/mcp/")
    call = next(t for t in response.json()["result"]["tools"] if t["name"] == "call")
    assert call["description"] == mcp._lean_call_description() and "title" not in call["inputSchema"]
    assert attempts == ["mcp_tools_list_served"]


@pytest.mark.parametrize(("percent", "draw", "weights"), [
    (0.0, 0.0, []),
    (10.0, 0.05, [10.0]),
    (10.0, 0.5, []),
    (100.0, 0.99, [1.0]),
])
async def test_tools_list_served_sampling_preserves_shaping(
    monkeypatch, posthog_events, percent, draw, weights,
):
    monkeypatch.setattr(get_settings(), "output_experiments", _config(lean=True, strip=True))
    monkeypatch.setattr(get_settings(), "mcp_tools_list_event_sample_percent", percent)
    monkeypatch.setattr(analytics.random, "random", lambda: draw)
    async with paired_mcp_session() as client:
        response = await _rpc(client, "tools/list", token="opaque-test-token", path="/mcp/")
    call = next(t for t in response.json()["result"]["tools"] if t["name"] == "call")
    assert call["description"] == mcp._lean_call_description() and "title" not in call["inputSchema"]
    events = await posthog_events("mcp_tools_list_served")
    assert [e["properties"]["sample_weight"] for e in events] == weights


def _remove_title(node):
    if isinstance(node.get("title"), str):
        del node["title"]
    return node


@pytest.mark.parametrize("prior,projection,openai,hub", [
    (0, 0, False, False), (1, 1, False, False), (1, 1, True, False), (1, 0, False, True),
])
async def test_only_the_selected_parts_of_the_visible_list_change(monkeypatch, prior, projection, openai, hub):
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_prior_review_rate", prior)
    monkeypatch.setattr(settings, "mcp_call_projection_rate", projection)
    monkeypatch.setattr(settings, "hub_enabled", hub)
    monkeypatch.setattr(settings, "hub_teams", "")
    monkeypatch.setattr(settings, "hub_users", "")
    headers = {"User-Agent": "openai-mcp/1" if openai else "test"}
    async with paired_mcp_session() as client:
        async def listing(**arms):
            monkeypatch.setattr(settings, "output_experiments", _config(**arms))
            return await _rpc(client, "tools/list", token="opaque-test-token", path="/mcp/", extra_headers=headers)

        control = await listing()
        tools = control.json()["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(names) == (16 if hub else 11 if openai else 13)
        assert names & {"review", "mark"} == (set() if openai else {"review", "mark"})
        assert names & mcp._HUB_TOOL_NAMES == (mcp._HUB_TOOL_NAMES if hub else set())
        call = next(t for t in tools if t["name"] == "call")
        assert ("prior" in call["inputSchema"]["properties"]) is (bool(prior) and not openai)
        assert ("response_fields" in call["inputSchema"]["properties"]) is bool(projection)
        assert ("projection" in call["outputSchema"]["properties"]) is bool(projection)

        for lean, strip in [(True, False), (False, True), (True, True)]:
            reply = await listing(lean=lean, strip=strip)
            expected = control.json()
            for tool in expected["result"]["tools"]:
                if lean and tool["name"] == "call":
                    tool["description"] = mcp._lean_call_description()
                    assert len(call["description"].encode()) - len(tool["description"].encode()) >= 1300
                if strip:
                    for field in ("inputSchema", "outputSchema"):
                        tool[field] = json.loads(json.dumps(tool[field]), object_hook=_remove_title)
            assert reply.json() == expected
            if strip and not lean:
                saved = _input_bytes(tools) - _input_bytes(reply.json()["result"]["tools"])
                assert saved >= (1000 if openai else 1300)
                assert len(control.content) - len(reply.content) >= 4500


@pytest.mark.parametrize("hub", [False, True])
def test_lean_call_keeps_the_guardrails_before_host_truncation(monkeypatch, hub):
    monkeypatch.setattr(get_settings(), "hub_enabled", hub)
    text = mcp._lean_call_description()
    data = text.encode("utf-8")
    assert data.isascii() and 1650 <= len(data) <= 1950
    assert ("Hub" in text) is hub and ("<team-slug>.<name>" in text) is hub
    core = [
        "`endpoint_id`", "`catalog_search`", "'<tool-name>/<path>'", "`my_tools`",
        "`params` is the query string for GET or the JSON body (object or array) for POST",
        "injects credentials", "prepaid balance", "tools and keys are unmetered", "`catalog_get`",
        mcp._CALL_PRICE_NOTICE, "`max_cost_usd`", "`idempotency_key`", "timeout or disconnect",
        "without a second charge", "Never reuse a key for new work",
        "without a key, check `call_result` first. Do not call again.",
        "type and size of a binary response", "For raw audio use `call_media`.",
    ]
    if hub:
        core.append("'<team-slug>.<name>' with its inputs in `params`")
    for rule in core:
        start = data.index(rule.encode())
        assert start < 1000 and start + len(rule.encode()) <= 1000, rule
    for rule in (
        "`query` always sets the query string", "List values expand to repeated keys",
        'null query value is omitted. Send "" explicitly', "`body` always sets the request body",
        "implies POST", "Objects and arrays become JSON", "Strings are sent raw",
        "`content_type`", "`Content-Type` header", "detects JSON", "path or query parameters",
        "`query` + `body`", "`headers` for routing controls and upstream headers",
        "Injected credentials always win", "`form`", "`uploads`", "`name`", "`filename`", "`data_base64`",
    ):
        assert rule in text
    assert mcp._SEARCH_CALL_GUIDANCE not in text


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


async def test_gate_preserves_sdk_models_and_only_deals_for_lists(monkeypatch):
    monkeypatch.setattr(get_settings(), "output_experiments", _config(lean=True, strip=True))
    original = ListToolsResult(tools=await mcp.mcp.list_tools())
    before = original.model_dump_json()

    async def next_handler(ctx):
        return original

    gate = mcp._LeanSchemaGate()
    ctx = SimpleNamespace(method="tools/list", request=SimpleNamespace(headers={}))
    assert await gate(ctx, next_handler) is original
    ctx.request.headers["Authorization"] = "Bearer opaque-test-token"
    shown = await gate(ctx, next_handler)
    assert isinstance(shown, ListToolsResult)
    call = next(t for t in shown.tools if t.name == "call")
    assert call.description == mcp._lean_call_description()
    for schema in (call.input_schema, call.output_schema):
        assert schema and "title" not in schema
    assert original.model_dump_json() == before
    ctx.method = "tools/call"
    monkeypatch.setattr(output_experiments, "arms", lambda _: pytest.fail("unexpected deal"))
    assert await gate(ctx, next_handler) is original


async def test_stripped_schemas_validate_real_team_requests_and_replies(clients, monkeypatch):
    token = await _register_echo(clients)
    monkeypatch.setattr(get_settings(), "output_experiments", _config(strip=True))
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
    for config in ("", _config(), _config(lean=True, strip=True)):
        monkeypatch.setattr(get_settings(), "output_experiments", config)
        mcp._capture_mcp_event(event, token, props)
    mcp._capture_mcp_event(event, "", props)
    mcp._capture_mcp_event(event, token, props, source=mcp._DIRECTORY_SURFACE.event_source)
    events = await posthog_events(event)
    assert token not in json.dumps(events)
    assert [{k: v for k, v in e["properties"].items() if k.startswith("exp_")} for e in events] == [
        {}, {"exp_mcp_call_desc": "control", "exp_mcp_schema_titles": "control"},
        {"exp_mcp_call_desc": "lean", "exp_mcp_schema_titles": "strip"}, {}, {},
    ]


async def test_the_same_bearer_gets_the_same_list_and_refusal_arms(monkeypatch, posthog_events):
    config = json.loads(_config())
    for factor in config.values():
        factor["arms"] = dict.fromkeys(factor["arms"], 50)
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(config))
    cells = {}
    for uid in range(100):
        token = session.make_identity(uid)
        arms = output_experiments.arms(token)
        cells[arms["mcp_call_desc"], arms["mcp_schema_titles"]] = token
        if len(cells) == 4:
            break
    assert len(cells) == 4
    async with paired_mcp_session() as client:
        for (desc, titles), token in cells.items():
            listed = await _rpc(client, "tools/list", token=token, path="/mcp/")
            call = next(t for t in listed.json()["result"]["tools"] if t["name"] == "call")
            assert (call["description"] == mcp._lean_call_description()) is (desc == "lean")
            assert ("title" in call["inputSchema"]) is (titles == "control")
            await _rpc(client, "tools/call", {"name": "call", "arguments": {"unknown": 1}}, token, path="/mcp/")
    events = await posthog_events("mcp_call_refused")
    assert [(e["properties"]["exp_mcp_call_desc"], e["properties"]["exp_mcp_schema_titles"])
            for e in events] == list(cells)


@pytest.mark.parametrize("source", ["mcp", "claude-connector", "cli"])
def test_discovery_only_attributes_the_tool_list_to_team_mcp(source):
    arms = {"aa": "a", "mcp_call_desc": "lean", "mcp_schema_titles": "strip"}
    asker = discovery_events.Asker(source, "token", None, arms=arms)
    assert {k: v for k, v in asker.properties().items() if k.startswith("exp_")} == (
        output_experiments.properties(arms) if source == "mcp" else {"exp_aa": "a"})
