"""Team call's opt-in JSON selection at the MCP transport and storage boundaries."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from mcp.types import CallToolResult, ListToolsResult

from conftest import mcp_text_result, stub_mcp_calls
from test_archive import EP, platform_on as platform_on, shadow as shadow
from test_mcp import _modern_rpc
from test_mcp_directory import _call_tool, _rpc, paired_mcp_session

from treg import archive, audit, jsonshape, mcp
from treg.config import get_settings


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_call_schema_and_argument_hints_include_response_fields(clients, monkeypatch, path):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "mcp_prior_review_rate", 0)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={"id": 1, "other": 2}))
    async with paired_mcp_session() as client:
        listed = await _rpc(client, "tools/list", token=token, path=path)
        tool = next(t for t in listed.json()["result"]["tools"] if t["name"] == "call")
        props = tool["inputSchema"]["properties"]
        assert props.keys() == set(mcp._call_arguments(mcp.call)) - {"prior"}
        assert props["response_fields"]["description"] == mcp.CALL_RESPONSE_FIELDS_DESCRIPTION
        assert props["response_fields"]["anyOf"] == [
            {"type": "array", "items": {"type": "string"}, "maxItems": jsonshape.MAX_FIELDS},
            {"type": "null"}]
        assert props["response_fields"]["default"] is None
        assert not {"prior", "fields", "max_items", "summary"} & props.keys()
        assert "projection" in tool["outputSchema"]["properties"]
        bad = await _call_tool(client, "call", {"endpoint_id": EP, "bad": 1}, token, path=path)
        assert "response_fields" in bad["hint"]
        selected = await _call_tool(client, "call", {"endpoint_id": EP, "response_fields": ["id"]}, token, path=path)
        assert selected["projection"]["applied"] and selected["body"] == {"id": 1}


async def test_response_fields_visible_independently_of_prior(monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_prior_review_rate", 1)
    async with paired_mcp_session() as client:
        for name in ("openai-mcp", "codex-mcp-client", "test"):
            listed = await _modern_rpc(client, "tools/list", client_name=name)
            tool = next(t for t in listed.json()["result"]["tools"] if t["name"] == "call")
            props = tool["inputSchema"]["properties"]
            assert ("prior" in props) is (name == "test")
            assert "response_fields" in props and "projection" in tool["outputSchema"]["properties"]


async def test_schema_gate_preserves_the_shared_sdk_tool(monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_prior_review_rate", 0)
    ctx = SimpleNamespace(method="tools/list", request=SimpleNamespace(headers={"Authorization": "Bearer test"}))
    shared = next(tool for tool in await mcp.mcp.list_tools() if tool.name == "call")

    async def listed(_):
        return ListToolsResult(tools=[shared])

    result = await mcp._CallSchemaGate()(ctx, listed)
    tool, = result.tools
    assert "prior" in shared.input_schema["properties"]
    assert tool.input_schema["properties"].keys() == shared.input_schema["properties"].keys() - {"prior"}
    assert "response_fields" in tool.input_schema["properties"]
    assert tool.output_schema == shared.output_schema


@pytest.mark.parametrize("wire", [False, True])
async def test_schema_gate_does_not_mutate_call_result(wire):
    ctx = SimpleNamespace(method="tools/call", params={"name": "call"})
    content = {"body": {"projection": "provider"}, "projection": None}
    shared = ({"structuredContent": content} if wire else CallToolResult(content=[], structured_content=content))

    async def called(_):
        return shared

    result = await mcp._CallSchemaGate()(ctx, called)
    assert result is shared
    assert (result["structuredContent"] if wire else result.structured_content) == {
        "body": {"projection": "provider"}, "projection": None,
    }


async def test_response_fields_is_team_call_only(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    seen = stub_mcp_calls(monkeypatch, lambda _: pytest.fail("unexpected call"))
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            tool = "call_media"
            listed = await _rpc(client, "tools/list", token=token, path=path)
            schema = next(t for t in listed.json()["result"]["tools"] if t["name"] == tool)
            assert "response_fields" not in schema["inputSchema"]["properties"]
            assert "projection" not in (schema.get("outputSchema") or {}).get("properties", {})
            out = await _call_tool(client, tool, {"endpoint_id": EP, "response_fields": ["id"]}, token, path=path)
            assert "does not take 'response_fields'" in out["error"]
            assert "response_fields" not in out["hint"]
    assert seen == []


async def test_top_level_fields_is_always_refused_before_spend(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(mcp, "_call_grant", lambda *a, **kw: pytest.fail("reached grant"))
    seen = stub_mcp_calls(monkeypatch, lambda _: pytest.fail("unexpected call"))
    async with paired_mcp_session() as client:
        for value in (["basic_info.name"], "id,name", {"email": True}):
            out = await _call_tool(client, "call", {"endpoint_id": EP, "fields": value}, token, path="/mcp/")
            assert "does not take 'fields'" in out["error"]
            assert "provider's own fields parameter in params, query, or body" in out["hint"]
            assert "Use response_fields to select JSON paths from the reply" in out["hint"]
    assert seen == []


async def test_projection_refusal_precedes_grant_and_spend(clients, shadow, posthog_events, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]

    async def balance():
        return (await clients.get(f"/orgs/{org_id}/balance")).json()["balance_micro"]

    before = await balance()
    monkeypatch.setattr(mcp, "_call_grant", lambda *a, **kw: pytest.fail("reached grant"))
    seen = stub_mcp_calls(monkeypatch, lambda _: pytest.fail("unexpected call"))
    invalid = [["a..b"], ["body."], ["body..a"], ["body." + "x" * 116], ["id"] * 21, ["x" * 121], [""], [12]]
    masks = [["id,name"], ["candidates(id)"], ["a("], ["a)"], ["a{"], ["a}"], "id,name", "id", "", {"email": True}, {}]
    cases = invalid + masks
    async with paired_mcp_session() as client:
        for fields in cases:
            payload = {"name": "call", "arguments": {"endpoint_id": EP, "response_fields": fields}}
            response = await _rpc(client, "tools/call", payload, token, path="/mcp/")
            out = mcp_text_result("call", response.json())
            structured = response.json()["result"]["structuredContent"]
            assert out["error"] == structured["error"] and out["endpoint_id"] == EP
            assert out["hint"] == structured["hint"]
            if not isinstance(fields, list) or len(fields) > jsonshape.MAX_FIELDS:
                assert out["error"].startswith("response_fields must be")
            assert "nothing was sent or charged" in out["hint"]
            assert ("put it in params, query, or body" in out["hint"]) is (fields in masks)
            assert await mcp.call(EP, response_fields=fields, ctx=ctx) == out
    assert not seen and before == await balance()
    failures = await posthog_events("mcp_call_refused")
    assert [e["properties"]["failure_kind"] for e in failures] == ["invalid_projection"] * (2 * len(cases))
    assert all(word not in json.dumps(failures) for word in ("candidates", "email", "id,name"))


async def test_sdk_parses_stringified_selection_before_validation(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    seen = stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={"a": 1, "b": 2, "c": 3}))
    async with paired_mcp_session() as client:
        args = {"endpoint_id": EP, "response_fields": '["a","b"]'}
        out = await _call_tool(client, "call", args, token, path="/mcp/")
        assert out["projection"]["applied"] and out["body"] == {"a": 1, "b": 2}
        bad = await _call_tool(client, "call", args | {"response_fields": [12], "max_cost_usd": -1}, token, path="/mcp/")
        assert "max_cost_usd" in bad["error"]
    assert len(seen) == 1


@pytest.mark.parametrize("kind", ["mark", "review"])
async def test_projection_keeps_invites_numbers_and_provider_fields(clients, monkeypatch, posthog_events, kind):
    token = clients.headers["X-Treg-Token"]
    rows = [{"id": 9, "score": 2.75, "other": True}, {"other": 3}, False, {"score": None}]
    response = httpx.Response(200, json={"items": rows, "other": True}, headers={
        "X-Treg-Hint": kind, "X-Treg-Hint-Text": "mark the rows", "X-Treg-Call-Id": "call-selected",
        "X-Treg-Cost-Micro": "1000"})
    seen = stub_mcp_calls(monkeypatch, lambda _: response)
    args = {"endpoint_id": EP, "params": {"fields": "id,name"}}
    async with paired_mcp_session() as client:
        async def send(**kwargs):
            return await _rpc(client, "tools/call", {"name": "call", "arguments": args | kwargs}, token, path="/mcp/")

        plain = await send()
        assert plain.content == (await send(response_fields=None)).content == (await send(response_fields=[])).content
        full = mcp_text_result("call", plain.json())
        assert "projection" not in full and full["body"] == response.json() and full["hint"]
        selected = (await send(response_fields=["items[].id", "items[].score"])).json()["result"]
    for out in (selected["structuredContent"], json.loads(selected["content"][0]["text"])):
        assert list(out)[-2:] == ["projection", "body"]
        assert out["projection"] == {"applied": True, "full_bytes": len(response.content)}
        assert out["body"] == {"items": [{"id": 9, "score": 2.75}, {}, None, {"score": None}]}
        assert out["hint"] == full["hint"] and out["cost_usd"] == full["cost_usd"]
    assert all(c.request.url.params["fields"] == "id,name" for c in seen)
    assert len({c.request.url for c in seen}) == 1
    invites = [e["properties"] for e in await posthog_events("mcp_hint_rendered")]
    assert len(invites) == 4 and all(p["rendered"] and p["kind"] == kind for p in invites)


@pytest.mark.parametrize(("body", "fields", "expected", "missing"), [
    ({"items": [{"name": "one", "extra": 2}]}, ["body.items[].name"], {"items": [{"name": "one"}]}, []),
    ([{"id": 1, "other": 2}, {"other": 3}], ["body.id", "body.absent"], [{"id": 1}, {}], ["body.absent"]),
    ({"body": {"id": 1, "other": 2}, "id": 3}, ["body.id"], {"body": {"id": 1}}, []),
    ({"body": None, "id": 1, "other": 2}, ["body.id", "id"], {"id": 1}, ["body.id"]),
    ({"a": None, "other": 2}, ["a", "missing", "missing"], {"a": None}, ["missing"]),
    ({"a": 1, "other": 2}, ["body.a", "a", "body.z", "b", "z", "body.b"], {"a": 1}, ["body.z", "b"]),
])
def test_call_projection_matches_unique_paths_and_reports_first_spelling(body, fields, expected, missing):
    projected, meta = mcp._project_call_body(body, fields, None, 123)
    assert projected == expected
    assert meta == {"applied": True, "full_bytes": 123, **({"missing_fields": missing} if missing else {})}


@pytest.mark.parametrize(("body", "fields", "missing"), [
    ({"other": 1}, ["a", "a"], ["a"]),
    ({"id": 1}, ["body.body.id", "body.id_missing", "id_missing"], ["body.body.id", "body.id_missing"]),
    ({"body": {}, "id": 1}, ["body.id"], ["body.id"]),
    ([{"other": 1}], ["body.id", "id"], ["body.id"]),
    ([], ["body.id", "[]"], ["body.id", "[]"]),
    ({}, ["body.id"], ["body.id"]),
])
def test_call_projection_without_matches_keeps_full_body(body, fields, missing):
    projected, meta = mcp._project_call_body(body, fields, None, 123)
    assert projected == body
    assert meta == {"applied": False, "reason": "missing_fields", "missing_fields": missing}


@pytest.mark.parametrize("applied", [False, True])
async def test_missing_paths_are_bounded_and_counted(clients, monkeypatch, applied):
    token = clients.headers["X-Treg-Token"]
    body = {"id": "漢", "other": 2}
    response = httpx.Response(200, json=body)
    stub_mcp_calls(monkeypatch, lambda _: response)
    paths = [f'body.data["{i}{"漢" * 100}"]' for i in range(19)]
    fields = ["id", *paths] if applied else paths
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {"endpoint_id": EP, "response_fields": fields}, token, path="/mcp/")
    assert out["body"] == ({"id": "漢"} if applied else body) and "hint" not in out
    meta = out["projection"]
    assert meta["applied"] is applied
    assert len(json.dumps(meta, ensure_ascii=False, indent=2).encode()) <= mcp._MAX_PAGE_PROJECTION_BYTES
    assert 0 < meta["missing_fields_omitted"] < len(paths)
    assert meta["missing_fields"] == paths[:-meta["missing_fields_omitted"]]


async def test_routed_projection_preserves_all_metadata(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    meta = {"next_cursor": "next", "incomplete": True, "capped": True, "charged_micro": 100, "tried": ["one"]}
    body = {"items": [{"id": 1, "name": "other"}], "_treg": meta, "other": 1}
    response = httpx.Response(200, json=body, headers={"X-Treg-Route-Outcome": "hit"})
    stub_mcp_calls(monkeypatch, lambda _: response)
    async with paired_mcp_session() as client:
        for fields in (["items[].id"], ["items[].id", "_treg.next_cursor"]):
            out = await _call_tool(client, "call", {"endpoint_id": "treg.web.search", "response_fields": fields},
                                   token, path="/mcp/")
            assert out["body"] == {"items": [{"id": 1}], "_treg": meta}
        args = {"endpoint_id": "treg.web.search", "response_fields": ["body.items[].id", "body.absent"]}
        partial = await _call_tool(client, "call", args, token, path="/mcp/")
        assert partial["body"] == {"items": [{"id": 1}], "_treg": meta}
        assert partial["projection"] == {
            "applied": True, "full_bytes": len(response.content), "missing_fields": ["body.absent"],
        }
        missed = await _call_tool(client, "call", args | {"response_fields": ["absent"]}, token, path="/mcp/")
        assert missed["body"] == body
        assert missed["projection"] == {"applied": False, "reason": "missing_fields", "missing_fields": ["absent"]}
        for endpoint in (EP, "own/read"):
            direct = await _call_tool(client, "call", {"endpoint_id": endpoint, "response_fields": ["items[].id"]},
                                      token, path="/mcp/")
            assert direct["body"] == {"items": [{"id": 1}]}


async def test_call_projection_bypasses_keep_full_answers(clients, monkeypatch):
    from test_tasks import EP as async_id, _descriptor

    token = clients.headers["X-Treg-Token"]
    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    body = {"id": "task", "status": "starting"}
    nested = {"id": [[[[1]]]]}
    for _ in range(jsonshape.MAX_JSON_DEPTH):
        nested["id"] = [nested["id"]]
    cases = [
        ("not_2xx", EP, httpx.Response(400, json=body, headers={"X-Treg-Upstream-Failed": "failed"})),
        ("upstream_failed", EP, httpx.Response(200, json=body, headers={"X-Treg-Upstream-Failed": "failed"})),
        ("async_pending", EP, httpx.Response(202, json=body)),
        ("async_pending", EP, httpx.Response(200, json=body, headers={"X-Treg-Route-Outcome": "pending"})),
        ("async_pending", EP, httpx.Response(200, json=body, headers={"X-Treg-Reserved-Micro": "0"})),
        ("async_pending", async_id, httpx.Response(201, json=body, headers={"X-Treg-Async": json.dumps(_descriptor())})),
        ("empty", EP, httpx.Response(200, json=body, headers={"X-Treg-Result-State": "empty"})),
        ("empty", "treg.web.search", httpx.Response(200, json={"id": None, "raw": {"name": "fallback"}},
                                                   headers={"X-Treg-Route-Outcome": "miss"})),
        ("not_json", EP, httpx.Response(200, text="plain text")),
        ("not_json", EP, httpx.Response(200, json=123)),
        ("too_large", EP, httpx.Response(200, json={"id": 1, "large": "x" * (8 * 1024 * 1024)})),
        ("too_deep", EP, httpx.Response(200, json=nested)),
        ("too_complex", EP, httpx.Response(200, json={"id": [0] * 200_000, "other": 1})),
    ]
    for reason, endpoint, response in cases:
        seen = stub_mcp_calls(monkeypatch, lambda _, r=response: r)
        result = await mcp.call(endpoint, response_fields=["id"], ctx=ctx)
        assert len(seen) == 1
        assert result["body"] == mcp._body(response)
        assert result["projection"] == {"applied": False, "reason": reason}
        if endpoint == async_id:
            assert result["async_task"]["task_id"] == "task"
        if "X-Treg-Result-State" in response.headers:
            assert result["result_state"] == "empty" and "no match" in result["hint"]


@pytest.mark.parametrize("size", [0, 64_001])
async def test_unexpected_projection_error_keeps_paid_answer(clients, monkeypatch, size):
    ctx = SimpleNamespace(headers={"authorization": "Bearer " + clients.headers["X-Treg-Token"]})
    body = {"id": 1, "other": "x" * size}
    response = httpx.Response(200, json=body, headers={"X-Treg-Cost-Micro": "1000"})
    seen = stub_mcp_calls(monkeypatch, lambda _: response)

    def fail(*args, **kwargs):
        raise RuntimeError("projection failed")

    monkeypatch.setattr(jsonshape, "project_json", fail)
    out = await mcp.call(EP, response_fields=["id"], ctx=ctx)
    assert len(seen) == 1 and out["body"] == body and out["cost_usd"] == 0.001
    assert out["projection"] == {"applied": False, "reason": "unsupported_json"}


async def test_large_projection_offloads_and_uses_parsed_body(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    project = jsonshape.project_json
    threads = []

    def record(value, **kwargs):
        threads.append(threading.get_ident())
        assert isinstance(value["score"], float)
        return project(value, **kwargs)

    monkeypatch.setattr(jsonshape, "project_json", record)
    monkeypatch.setattr(jsonshape, "parse_json", lambda _: pytest.fail("reparsed the answer"))
    for size in (64_000, 64_001, 8 * 1024 * 1024):
        response = httpx.Response(200, content=b'{"score":0.25}'.ljust(size))
        stub_mcp_calls(monkeypatch, lambda _, r=response: r)
        out = await mcp.call(EP, response_fields=["score"], ctx=ctx)
        assert out["body"] == {"score": 0.25} and out["projection"] == {"applied": True, "full_bytes": size}
    assert [t == threading.get_ident() for t in threads] == [True, False, False]


async def test_large_answer_skips_projection_without_selected_fields(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    response = httpx.Response(200, json={"id": 1, "other": "x" * 65_536})
    stub_mcp_calls(monkeypatch, lambda _: response)
    monkeypatch.setattr(mcp, "_finish_call_projection", lambda *a, **kw: pytest.fail("unexpected projection"))
    for args in ({}, {"response_fields": None}, {"response_fields": []}):
        plain = await mcp.call(EP, ctx=ctx, **args)
        assert "projection" not in plain and plain["body"] == response.json()


async def test_replay_and_archive_keep_the_full_paid_answer(clients, shadow, monkeypatch, posthog_events):
    from test_marketplace_call import _balance
    from treg.application.call import service

    token = clients.headers["X-Treg-Token"]
    relay = service.relay
    sent = []

    async def count(*args, **kwargs):
        sent.append(1)
        return await relay(*args, **kwargs)

    monkeypatch.setattr(service, "relay", count)
    args = {"endpoint_id": EP, "params": {"aweme_id": "7"}, "idempotency_key": "same-request"}
    before = await _balance(clients)
    async with paired_mcp_session() as client:
        first = await _call_tool(client, "call", args | {"response_fields": ["query"]}, token, path="/mcp/")
        assert first["body"] == {"query": args["params"]} and first["projection"]["applied"]
        after = await _balance(clients)
        assert before > after
        await archive.drain()
        await audit.drain()
        again = await _call_tool(client, "call", args | {"response_fields": ["raw_path"]}, token, path="/mcp/")
        full = await _call_tool(client, "call", args, token, path="/mcp/")
        saved = await _call_tool(client, "call_result", {"call_id": first["call_id"]}, token, path="/mcp/")
    assert again["replayed"] and full["replayed"] and again["hint"] == full["hint"]
    assert again["body"] == {"raw_path": full["body"]["raw_path"]}
    assert full["body"]["query"] == args["params"] and "projection" not in full
    archived = json.loads(saved["result"]["response"]["body_text"])
    assert archived["raw_path"] == full["body"]["raw_path"] and archived["query"] == args["params"]
    assert sent == [1] and await _balance(clients) == after
    read, = await posthog_events("mcp_call_result_called")
    assert read["properties"]["call_id"] == first["call_id"]
