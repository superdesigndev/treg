"""MCP refusal, invitation, read and feedback events at their public tool boundaries."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import event

from conftest import stub_mcp_calls
from test_archive import _large_call, platform_on as platform_on, shadow as shadow
from test_mcp_directory import _call_tool, _rpc, paired_mcp_session

from treg import analytics, audit, mcp
from treg.application import call_history, old_calls
from treg.application.call_history import RESULT_PAGE_MAX_CHARS
from treg.application.caller_keys import caller_key
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.identity import api_keys, mcp_oauth, session
from treg.infra import db

REFUSED = "mcp_call_refused"
RECOVERY = "mcp_call_recovery_shown"
HINT = "mcp_hint_rendered"
RESULT = "mcp_call_result_called"
READ_ID = "tikhub.tiktok.video.comments"
WRITE_ID = "exa.web.search.deep"
PRIVATE_ID = "my-tool/v1/items"
INVALID_URL = "my-tool/v1/invalid\x00path"
UA = "test-mcp/" + "u" * 110
CALL_ID = "call-for-invitation"


def _context(token="", *, headers=None, name=""):
    return SimpleNamespace(
        headers={"Authorization": f"Bearer {token}", "User-Agent": UA, **(headers or {})},
        session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name=name))),
    )


def _access(token, org_id, *, scope="treg:catalog"):
    return mcp_oauth.make_access_token(
        user_id=session.read_identity_claims(token)["uid"], org_id=org_id,
        audience=mcp_oauth.mcp_resource_url(), scope=scope,
    )


async def _team(clients):
    team, = (await clients.get("/orgs")).json()
    return team


def _assert_event(captured, token, *, source="mcp", auth_kind="token", slug=None,
                  user_agent=UA[:100], client=None, duration=True):
    p = captured["properties"]
    assert p["source"] == source
    assert p["$process_person_profile"] is False
    assert p["$geoip_disable"] is True
    assert p["auth_kind"] == auth_kind
    assert captured["distinct_id"] == (caller_key(token) or "anonymous")
    assert p["mcp_caller"] == mcp._mcp_caller_id(token)
    assert "$groups" not in p and p.get("team") == slug
    assert p["mcp_user_agent"] == user_agent
    assert p["mcp_client"] == client
    if duration:
        assert type(p["duration_ms"]) is int and p["duration_ms"] >= 0
    else:
        assert "duration_ms" not in p
    return p


def _assert_refusal(p, failure_kind, tool, endpoint=None, count=None):
    ep = store.load().by_id[endpoint] if endpoint else {}
    assert p["failure_kind"] == failure_kind
    assert p["tool"] == tool
    assert p["endpoint_id"] == ep.get("id")
    assert p["provider"] == ep.get("provider")
    assert p["capability"] == ep.get("capability")
    assert p["did_you_mean_count"] == count
    assert "error_kind" not in p
    if failure_kind != "unknown_endpoint":
        assert not any(key.startswith("unknown_") and key != "unknown_arguments" for key in p)


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_scope_refused_once_per_request(clients, posthog_events, path):
    tool = "call"
    team = await _team(clients)
    token = _access(clients.headers["X-Treg-Token"], team["org_id"])
    variant = "free" if path == "/mcp/" else None
    asked = f"{READ_ID}:free" if variant else READ_ID
    params = {"name": tool, "arguments": {"endpoint_id": asked + "?secret=caller-value"}}
    async with paired_mcp_session() as client:
        response = await _rpc(client, "tools/call", params, token, {"User-Agent": UA}, path=path)
        other = await _rpc(client, "tools/call", {"name": "balance", "arguments": {}},
                           token, {"User-Agent": UA}, path=path)
    assert response.status_code == other.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert 'error="insufficient_scope"' in response.headers["WWW-Authenticate"]
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, auth_kind="oauth")
    _assert_refusal(p, "insufficient_scope", tool, endpoint=READ_ID)
    assert p["variant"] == variant
    assert "caller-value" not in json.dumps(p)
    balance, = await posthog_events("mcp_balance_called")
    p = _assert_event(balance, token, auth_kind="oauth")
    assert p["outcome"] == "insufficient_scope"

    async def unexpected(_ctx):
        pytest.fail("scope refusal reached the tool")

    ctx = _context(token, name="é" + "n" * 70)
    request = SimpleNamespace(method="tools/call", params=params, request=ctx, session=ctx.session)
    direct = await mcp._OAuthScopeGate(mcp._V1_TOOL_SCOPES)(request, unexpected)
    assert direct.is_error and direct.structured_content["error"] == "insufficient_scope"
    prior, captured = await posthog_events(REFUSED)
    _assert_refusal(prior["properties"], "insufficient_scope", tool, endpoint=READ_ID)
    p = _assert_event(captured, token, auth_kind="oauth", client="n" * 64)
    _assert_refusal(p, "insufficient_scope", tool, endpoint=READ_ID)


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
@pytest.mark.parametrize(("arguments", "failure", "private"), [
    ({"data": {"secret-field": "caller-value"}}, "unknown_argument", "caller-value"),
    ({"params": "not-a-dict"}, "invalid_arguments", "not-a-dict"),
])
async def test_argument_refusals(clients, posthog_events, path, arguments, failure, private):
    tool = "call"
    team = await _team(clients)
    token = clients.headers["X-Treg-Token"]
    params = {"name": tool, "arguments": {"endpoint_id": PRIVATE_ID, **arguments}}
    async with paired_mcp_session() as client:
        response = await _rpc(client, "tools/call", params, token, {"User-Agent": UA}, path=path)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    assert ("structuredContent" in result) is (failure == "unknown_argument")
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"])
    _assert_refusal(p, failure, tool)
    assert p["unknown_arguments"] == (["data"] if failure == "unknown_argument" else None)
    payload = json.dumps(p)
    assert private not in payload and PRIVATE_ID not in payload and "secret-field" not in payload


async def test_unknown_argument_names_are_bounded_and_omit_non_names(posthog_events):
    token = "opaque-test-token"
    names = ["", " \x00", " \tbo\ndéy2 ", "a" * 80, "a@example.test", "a sentence",
             "sk-test-value", *(f"z{i}" for i in range(9, -1, -1))]
    arguments = {"endpoint_id": PRIVATE_ID, **dict.fromkeys(names, "caller-value")}
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", arguments, token, path="/mcp/")
        assert "z9" in out["error"]
        await _call_tool(client, "call", {"\n": "caller-value", token: "caller-value"}, token, path="/mcp/")
    event, empty = await posthog_events(REFUSED)
    assert event["properties"]["unknown_arguments"] == ["body2", "a" * 64, *(f"z{i}" for i in range(8))]
    assert empty["properties"]["unknown_arguments"] is None
    assert "caller-value" not in json.dumps([event, empty]) and token not in json.dumps([event, empty])


@pytest.mark.parametrize(("arguments", "failure", "message"), [
    ({"max_cost_usd": 0}, "invalid_max_cost", "max_cost_usd must be a finite positive number"),
    ({"max_cost_usd": -1}, "invalid_max_cost", "max_cost_usd must be a finite positive number"),
    ({"max_cost_usd": 1, "headers": {"X-Treg-Route-Max-Cost": "2"}}, "max_cost_conflict",
     "max_cost_usd conflicts with the X-Treg-Route-Max-Cost header"),
])
async def test_team_call_ceiling_refusals(clients, posthog_events, arguments, failure, message):
    token = clients.headers["X-Treg-Token"]
    params = {"name": "call", "arguments": {"endpoint_id": READ_ID, **arguments}}
    async with paired_mcp_session() as client:
        response = await _rpc(client, "tools/call", params, token, {"User-Agent": UA}, path="/mcp/")
    assert response.json()["result"]["structuredContent"]["error"] == message
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, auth_kind="identity", slug=(await _team(clients))["slug"])
    _assert_refusal(p, failure, "call", READ_ID)


@pytest.mark.parametrize(("failure", "raw_id", "kw", "endpoint"), [
    ("missing_token", READ_ID, {}, READ_ID),
    ("unsafe_endpoint_id", "%2e%2e/private-caller-path", {}, None),
    ("unknown_endpoint", "exa.web.search.deepp", {}, None),
    ("body_params_conflict", WRITE_ID, {"method": "POST", "params": {}, "body": {}}, WRITE_ID),
    ("query_params_conflict", READ_ID, {"params": {}, "query": {}}, READ_ID),
    ("missing_token", READ_ID + "?tag=caller-value", {}, READ_ID),
    ("query_params_list", READ_ID, {"params": []}, READ_ID),
    ("multipart_conflict", WRITE_ID, {"method": "POST", "form": {}, "body": {}}, WRITE_ID),
    ("invalid_max_cost", WRITE_ID, {"max_cost_usd": 0}, WRITE_ID),
    ("invalid_max_cost", WRITE_ID, {"max_cost_usd": -1}, WRITE_ID),
    ("invalid_max_cost", WRITE_ID, {"max_cost_usd": float("nan")}, WRITE_ID),
    ("invalid_max_cost", WRITE_ID, {"max_cost_usd": True}, WRITE_ID),
    ("max_cost_conflict", READ_ID, {"max_cost_usd": 1.0, "headers": {"X-Treg-Route-Max-Cost": "2"}}, READ_ID),
    ("query_params_conflict", PRIVATE_ID, {"params": {}, "query": {}}, None),
])
async def test_call_preflight_refusals(monkeypatch, posthog_events, failure, raw_id, kw, endpoint):
    def must_not_call(*args, **kwargs):
        pytest.fail("refusal reached the call road")

    monkeypatch.setattr(mcp, "_run_call", must_not_call)
    token = "" if failure == "missing_token" else "opaque-test-token"
    result = await mcp._call_impl(raw_id, ctx=_context(token), **kw)
    assert "error" in result
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, auth_kind="token" if token else "anonymous")
    count = len(result["did_you_mean"]) if failure == "unknown_endpoint" else None
    _assert_refusal(p, failure, "call", endpoint, count)
    if failure == "unknown_endpoint":
        assert count > 0
        assert p["unknown_segments"] == 4 and p["unknown_known_provider"] is True
    if failure == "invalid_max_cost":
        assert result["error"] == "max_cost_usd must be a finite positive number"
        assert result["endpoint_id"] == endpoint
        assert result["hint"] == ("Omit `max_cost_usd` for no ceiling, or pass a positive USD amount "
                                  "such as 0.05. Nothing was sent.")
    assert "caller-value" not in json.dumps(p)
    if endpoint is None:
        assert raw_id not in json.dumps(p)


@pytest.mark.parametrize("raw,segments,known,routed,query,upper,slash", [
    ("  TrEg.private-name/Part?key=private-value#fragment  ", 2, True, True, True, True, True),
    ("  filtrat_finder.private-name#Private/ignored.part", 2, True, False, False, False, False),
    ("EXA.private-name", 2, True, False, False, True, False),
    (READ_ID + ".private-name?key=private-value", 5, True, False, True, False, False),
    ("treg", 1, True, False, False, False, False),
    ("private-name" + ".part" * 12 + "?Private/value.more", 10, False, False, True, False, False),
    ("   #Private/value.more?secret", 0, False, False, True, False, False),
])
async def test_unknown_endpoint_only_records_path_shape(posthog_events, raw, segments, known, routed, query, upper, slash):
    token = "opaque-test-token"
    ctx = _context(token)
    request = SimpleNamespace(request=ctx, session=ctx.session, params={"arguments": {"endpoint_id": raw}})
    mcp._capture_call_refused("unknown_endpoint", tool="call", started=0, ctx=request)
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token)
    _assert_refusal(p, "unknown_endpoint", "call")
    assert {k: v for k, v in p.items() if k.startswith("unknown_")} == {
        "unknown_arguments": None, "unknown_segments": segments, "unknown_known_provider": known,
        "unknown_has_routed_prefix": routed, "unknown_has_query": query, "unknown_has_upper": upper,
        "unknown_has_slash": slash,
    }
    for private in ("private-name", "private-value", "filtrat_finder", "Private/", "fragment", "secret"):
        assert private not in json.dumps(captured)


async def test_non_string_unknown_endpoint_has_no_shape(posthog_events):
    mcp._capture_call_refused("unknown_endpoint", tool="call",
                              started=0, raw_endpoint_id=["private-value"])
    event, = await posthog_events(REFUSED)
    assert {k for k in event["properties"] if k.startswith("unknown_")} == {"unknown_arguments"}
    assert "private-value" not in json.dumps(event)


@pytest.mark.parametrize(("failure", "endpoint", "arguments", "error", "guidance"), [
    ("body_params_conflict", WRITE_ID, {"params": {}, "body": {}},
     "give the request body as `body` OR `params`, not both", ["body={...}", "omit `params`"]),
    ("body_params_conflict", "brightdata.instagram.user.profile", {"params": {}, "body": []},
     "give the request body as `body` OR `params`, not both", ["query={...}", "body=[...]", "omit `params`"]),
    ("query_params_conflict", READ_ID, {"params": {}, "query": {}},
     "give the query string as `query` OR `params`, not both", ["merge", "params={...}", "omit `query`"]),
    ("query_params_list", READ_ID, {"params": []},
     "this endpoint takes query parameters, so `params` must be an object, not a list", ["object", "params={...}"]),
    ("query_params_list", "openmart.businesses.lookup.openmart", {"params": []},
     "this endpoint takes query parameters, so `params` must be an object, not a list", ["params={...}", "body=[...]"]),
    ("multipart_conflict", WRITE_ID, {"form": {}, "body": {}},
     "give a multipart request as `form`/`uploads`, not together with body or params",
     ["form={...}", "uploads=[...]", "omit `body` and `params`"]),
])
async def test_slot_refusal_keeps_error_and_event(
    clients, posthog_events, failure, endpoint, arguments, error, guidance,
):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {"endpoint_id": endpoint, **arguments}, token, path="/mcp/")
    assert out["endpoint_id"] == endpoint and out["error"] == error
    assert all(part in out["hint"].lower() for part in guidance)
    captured, = await posthog_events(REFUSED)
    _assert_refusal(captured["properties"], failure, "call", endpoint)


def _assert_dead_key(problem):
    assert problem["error"] == mcp._DEAD_KEY_ERROR
    assert problem["hint"].startswith("Do not retry treg MCP tools in this session.")
    for phrase in ("CLI login cannot refresh this live connection", "re-authenticate and restart the MCP client",
                   "treg mcp install --oauth", "separate from the CLI login", "treg update", "TREG_TOKEN"):
        assert phrase in problem["hint"]


@pytest.mark.parametrize(("tool", "args"), [
    ("call", {"endpoint_id": READ_ID}),
    ("call_media", {"endpoint_id": WRITE_ID, "body": {}}),
    ("balance", {}),
    ("my_tools", {}),
    ("call_result", {}),
    ("task_status", {"call_id": CALL_ID}),
    ("resources_list", {}),
])
async def test_dead_key_stops_team_tools_in_text_and_structured_content(clients, tool, args):
    async with paired_mcp_session() as client:
        reply = await _rpc(client, "tools/call", {"name": tool, "arguments": args}, "dead-token", path="/mcp/")
    result = reply.json()["result"]
    assert bool(result.get("isError")) is (tool == "call_media")
    for body in (json.loads(result["content"][0]["text"]), result["structuredContent"]):
        _assert_dead_key(body)
        assert body["detail"] == "invalid token"
        assert body["hint"].endswith(mcp._dead_mcp_key_problem()["hint"])
        if tool == "task_status":
            assert body["state"] == "error" and body["call_id"] == CALL_ID


async def _refusal_on_wire(client, token, tool, args):
    response = await _rpc(client, "tools/call", {"name": tool, "arguments": args}, token, path="/mcp/")
    result = response.json()["result"]
    assert not result.get("isError"), (tool, result)
    text = json.loads(result["content"][0]["text"])
    structured = result["structuredContent"]
    assert structured["detail"] == text["detail"]
    assert structured.get("hint") == text.get("hint")
    return structured


@pytest.mark.parametrize("kind", ["default", "additional"])
@pytest.mark.parametrize("detail", ["disabled key", "revoked key"])
async def test_key_refusals_keep_the_cause_and_repair_on_the_wire(clients, posthog_events, kind, detail):
    keys = f"/orgs/{(await _team(clients))['org_id']}/api-keys"
    if kind == "default":
        token = clients.headers["X-Treg-Token"]
        key = next(k for k in (await clients.get(keys)).json() if k["kind"] == api_keys.DEFAULT_KIND)
        revoke = "rotate"
    else:
        key = (await clients.post(keys, json={"name": "worker"})).json()
        token, revoke = key["secret"], "revoke"
    action = "disable" if detail == "disabled key" else revoke
    assert (await clients.post(f"{keys}/{key['id']}/{action}")).status_code == 200

    tools = {
        "balance": {}, "my_tools": {}, "resources_list": {}, "call_result": {},
        "task_status": {"call_id": CALL_ID}, "call": {"endpoint_id": READ_ID},
        "feedback": {"category": "other", "message": "Check this result."},
        "review": {"call_id": CALL_ID, "usefulness": "useful"},
        "mark": {"call_id": CALL_ID, "basis": "user_said", "items": [{"verdict": "wrong"}]},
    }
    async with paired_mcp_session() as client:
        for tool, args in tools.items():
            body = await _refusal_on_wire(client, token, tool, args)
            assert body["detail"] == detail, (tool, body)
            hint = body["hint"]
            if detail == "disabled key":
                assert "Signing in again does not enable it" in hint and "Team > API Keys" in hint
                assert "switch teams in MCP" in hint and "OAuth" in hint
                assert "/app#orgs/keys" in hint and "no longer valid" not in hint
                assert "re-authenticate and restart" not in hint
            else:
                assert "treg mcp install --oauth" in hint and "Team > API Keys" not in hint
    for event_name in (REFUSED, "mcp_balance_called"):
        captured, = await posthog_events(event_name)
        assert captured["properties"]["failure_kind"] == "dead_key"


@pytest.mark.parametrize("detail", ["disabled key", "revoked key", "invalid token"])
async def test_key_refused_after_team_lookup_keeps_the_hint(clients, monkeypatch, detail):
    async def refuse(grant, slug):
        raise HTTPException(401, detail)

    monkeypatch.setattr(mcp, "_member", refuse)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        for tool in ("balance", "my_tools", "resources_list", "call_result"):
            body = await _refusal_on_wire(client, token, tool, {})
            assert body["detail"] == detail
            assert ("Team > API Keys" if detail == "disabled key" else "treg mcp install --oauth") in body["hint"]


async def test_suspended_team_refusal_is_a_string_on_the_wire(clients, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    org_id = (await _team(clients))["org_id"]
    assert (await clients.patch(f"/orgs/{org_id}", json={"slug": "renamed"})).status_code == 200
    monkeypatch.setattr(get_settings(), "admin_token", "suspend-test")
    suspended = await clients.post(f"/admin/orgs/{org_id}/suspend", headers={"X-Treg-Token": "suspend-test"},
                                   json={"value": True})
    assert suspended.status_code == 200
    async with paired_mcp_session() as client:
        for tool in ("balance", "my_tools"):
            body = await _refusal_on_wire(client, token, tool, {})
            assert body["error"] and body["detail"] == "org suspended"


@pytest.mark.parametrize(("failure", "pinned", "me", "orgs"), [
    ("dead_key", None, (401, {}), (401, {})),
    ("team_unavailable", "missing-team", None, (200, [])),
    ("no_teams", None, (200, {}), (200, [])),
    ("ambiguous_team", None, (200, {}), (200, [{"slug": "first-team"}, {"slug": "second-team"}])),
    ("org_lookup_failed", None, (200, {}), (503, {"detail": "caller-value"})),
])
async def test_org_refusals(monkeypatch, posthog_events, failure, pinned, me, orgs):
    async def grant(token):
        return mcp._Grant(token, pinned or "")

    async def signed_in(_grant):
        status, body = me
        return None if status == 401 else SimpleNamespace(org_id=body.get("org_id"), org=body.get("org"))

    async def teams(_grant):
        status, body = orgs
        if status != 200:
            raise HTTPException(status, body.get("detail"))
        return body

    monkeypatch.setattr(mcp, "_grant", grant)
    async def unknown_caller(*_args):
        raise HTTPException(401, "invalid token")

    monkeypatch.setattr(mcp.callers, "member", unknown_caller)
    monkeypatch.setattr(mcp, "_signed_in", signed_in)
    monkeypatch.setattr(mcp, "_teams", teams)
    token = "opaque-test-token"
    result = await mcp._call_impl(PRIVATE_ID, ctx=_context(token))
    assert "error" in result
    if failure == "dead_key":
        _assert_dead_key(result)
    else:
        assert "Do not retry treg MCP tools" not in result.get("hint", "")
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token)
    _assert_refusal(p, failure, "call")
    balance = await mcp.balance(_context(token))
    assert balance == result
    event, = await posthog_events("mcp_balance_called")
    props = _assert_event(event, token)
    assert props["outcome"] == "org_error" and props["failure_kind"] == failure
    assert "http_status" not in props
    for private in (token, PRIVATE_ID, "first-team", "second-team", "missing-team", "caller-value"):
        assert private not in json.dumps([p, props])


@pytest.mark.parametrize(("failure", "uploads"), [
    ("upload_invalid", ["not-an-object"]),
    ("upload_invalid", [{"data_base64": "YQ=="}]),
    ("upload_invalid", [{"name": "caller-value"}]),
    ("upload_invalid", [{"name": "caller-value", "data_base64": "malformed|base64"}]),
    ("upload_too_large", None),
])
async def test_upload_refusals(clients, posthog_events, failure, uploads):
    token = clients.headers["X-Treg-Token"]
    team = await _team(clients)
    if uploads is None:
        encoded = base64.b64encode(bytes(30 * 1024 * 1024 + 1)).decode()
        uploads = [{"name": "caller-value", "data_base64": encoded}]
    result = await mcp._call_impl(WRITE_ID, ctx=_context(token), uploads=uploads)
    assert "upload" in result["error"]
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"])
    _assert_refusal(p, failure, "call", WRITE_ID)
    assert "caller-value" not in json.dumps(p)


@pytest.mark.parametrize("tool", ["call", "call_media"])
async def test_invalid_url_raises_and_records_only_the_preflight_refusal(clients, posthog_events, tool):
    token = clients.headers["X-Treg-Token"]
    team = await _team(clients)
    if tool == "call":
        with pytest.raises(httpx.InvalidURL):
            await mcp._call_impl(INVALID_URL, ctx=_context(token))
    else:
        params = {"name": tool, "arguments": {"endpoint_id": INVALID_URL, "body": {}}}
        async with paired_mcp_session() as client:
            response = await _rpc(client, "tools/call", params, token, {"User-Agent": UA}, path="/mcp/")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["isError"] and "structuredContent" not in result
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"])
    _assert_refusal(p, "invalid_url", tool)


async def test_media_forward_refusal_has_the_catalog_id(clients, posthog_events):
    result = await mcp._call_media_impl(f"{WRITE_ID}:free", body={}, headers=None, idempotency_key=None,
                                        ctx=_context(clients.headers["X-Treg-Token"]))
    assert result.is_error
    [event] = await posthog_events(REFUSED)
    _assert_refusal(event["properties"], "sponsored_not_offered", "call_media", endpoint=WRITE_ID)
    assert event["properties"]["variant"] == "free" and not await posthog_events()


async def test_media_preflight_and_sdk_validation(clients, posthog_events):
    async def media(token, endpoint_id):
        return await mcp._call_media_impl(endpoint_id, body={}, headers=None, idempotency_key=None,
                                          ctx=_context(token))

    missing = await media("", READ_ID)
    assert missing.is_error and missing.structured_content["error"] == "not authenticated"
    unsafe = await media("opaque-test-token", "../private")
    assert unsafe.is_error and "path segment" in unsafe.structured_content["error"]

    async with paired_mcp_session() as client:
        dead = await _rpc(client, "tools/call", {
            "name": "call_media", "arguments": {"endpoint_id": PRIVATE_ID, "body": {}},
        }, "dead-token", path="/mcp/")
        invalid = await _rpc(client, "tools/call", {
            "name": "call_media", "arguments": {"endpoint_id": PRIVATE_ID},
        }, "dead-token", path="/mcp/")
    _assert_dead_key(dead.json()["result"]["structuredContent"])
    invalid_result = invalid.json()["result"]
    assert invalid_result["isError"] and "structuredContent" not in invalid_result

    events = await posthog_events(REFUSED)
    assert [item["properties"]["failure_kind"] for item in events] == [
        "missing_token", "unsafe_endpoint_id", "dead_key", "invalid_arguments",
    ]
    assert all(item["properties"]["tool"] == "call_media" for item in events)
    assert PRIVATE_ID not in json.dumps(events)


async def test_capture_mcp_event_prefers_resolved_team_and_omits_groups(posthog_events):
    token = session.make_identity(1, org="pinned")
    for slug in ("resolved", "", None):
        mcp._capture_mcp_event(HINT, token, {}, team_slug=slug)
    mcp._capture_mcp_event(HINT, "", {})
    events = [e["properties"] for e in await posthog_events(HINT)]
    assert [p.get("team") for p in events] == ["resolved", "pinned", "pinned", None]
    assert "team" not in events[-1]
    assert all("$groups" not in p and p["$geoip_disable"] and not p["$process_person_profile"] for p in events)


async def test_disabled_capture_does_not_inspect_auth_or_catalog(monkeypatch):
    monkeypatch.setattr(get_settings(), "posthog_key", "")

    def unexpected(*args, **kwargs):
        pytest.fail("disabled capture inspected attribution or the catalog")

    monkeypatch.setattr(mcp, "_auth_kind", unexpected)
    monkeypatch.setattr(mcp, "_mcp_caller_id", unexpected)
    monkeypatch.setattr(store, "load", unexpected)
    monkeypatch.setattr(analytics, "capture", unexpected)
    ctx = _context()
    refusal = await mcp._call_impl(READ_ID, ctx=ctx)
    result = await mcp.call_result(ctx)
    assert refusal == result == await mcp.balance(ctx) == mcp._need_token()


@pytest.mark.parametrize(("tool", "args", "extra"), [
    ("balance", {}, {"sample_weight": 1.0}),
    ("my_tools", {}, {"count": 0}),
    ("resources_list", {"provider": "caller-value", "kind": "private-filter"},
     {"result_source": "platform", "count": 0}),
    ("feedback", {"category": "quality", "message": "caller-value", "call_ids": ["private-call"],
                  "endpoint_id": "private.endpoint"}, {"category": "quality"}),
])
async def test_tool_usage_success_and_missing_token(clients, posthog_events, tool, args, extra):
    team = await _team(clients)
    token = _access(clients.headers["X-Treg-Token"], team["org_id"], scope="treg:read treg:catalog")
    async with paired_mcp_session() as client:
        out = await _call_tool(client, tool, args, token, {"User-Agent": UA}, path="/mcp/")
        assert "error" not in out and "detail" not in out
        missing = await _rpc(client, "tools/call", {"name": tool, "arguments": args},
                             extra_headers={"User-Agent": UA}, path="/mcp/")
        assert missing.status_code == 401
    success, refused = await posthog_events(f"mcp_{tool}_called")
    p = _assert_event(success, token, auth_kind="oauth", slug=team["slug"])
    assert p["tool"] == tool and p["outcome"] == "ok"
    assert {k: p[k] for k in extra} == extra
    q = _assert_event(refused, "", auth_kind="anonymous")
    assert q["tool"] == tool and q["outcome"] == "missing_token"
    common = {"$lib", "$process_person_profile", "$geoip_disable", "team", "archive_config", "build",
              "source", "mcp_caller", "auth_kind", "mcp_client", "mcp_user_agent", "tool", "outcome", "duration_ms"}
    assert (p.keys() | q.keys()) == common | extra.keys()
    for private in (token, "caller-value", "private-filter", "private-call", "private.endpoint"):
        assert private not in json.dumps([success, refused])
    assert not await posthog_events(REFUSED)


@pytest.mark.parametrize("tool", ["balance", "my_tools", "resources_list"])
async def test_account_read_refusals_and_exception(posthog_events, monkeypatch, tool):
    read = getattr(mcp, tool)
    token = "dead-token"
    ctx = _context(token, name="current-host", headers={"X-Treg-End-User": "private-user"})
    assert (await read(ctx))["error"] == "end_user_unsupported"
    assert (await read(_context(token)))["error"] == mcp._DEAD_KEY_ERROR

    async def fail(grant):
        raise RuntimeError("caller-value")

    monkeypatch.setattr(mcp, "_resolve_org", fail)
    with pytest.raises(RuntimeError, match="caller-value"):
        await read(_context(token))
    events = await posthog_events(f"mcp_{tool}_called")
    assert [e["properties"]["outcome"] for e in events] == ["end_user_blocked", "org_error", "error"]
    _assert_event(events[0], token, client="current-host")
    assert "private-user" not in json.dumps(events) and "caller-value" not in json.dumps(events)


async def test_alias_balance_usage(clients, posthog_events):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "balance", {}, token, {"User-Agent": UA}, path="/mcp/v2/")
    assert set(out) == {"team", "team_name", "identity", "balance_micro", "balance_usd", "holds_micro"}
    event, = await posthog_events("mcp_balance_called")
    p = _assert_event(event, token, auth_kind="identity", slug=out["team"])
    assert p["outcome"] == "ok" and p.keys() & out.keys() == {"team"}
    assert p["team"] == out["team"]
    assert "failure_kind" not in p and "http_status" not in p


@pytest.mark.parametrize(("status", "failure"), [
    (400, "member_bad_request"),
    (401, "member_unauthorized"),
    (403, "member_forbidden"),
    (503, "member_lookup_failed"),
])
async def test_balance_member_refusal_keeps_the_body_and_records_only_status_and_kind(
    clients, posthog_events, monkeypatch, status, failure,
):
    token = clients.headers["X-Treg-Token"]
    detail = "private-detail user@example.test"

    async def refuse(grant, slug):
        raise HTTPException(status, detail)

    monkeypatch.setattr(mcp, "_member", refuse)
    out = await mcp.balance(_context(token))
    assert out == {"error": "could not read the balance", "detail": detail}
    event, = await posthog_events("mcp_balance_called")
    p = _assert_event(event, token, auth_kind="identity", slug=(await _team(clients))["slug"])
    assert p["outcome"] == "error" and p["failure_kind"] == failure
    assert type(p["http_status"]) is int and p["http_status"] == status
    for private in (token, "private-detail", "user@example.test"):
        assert private not in json.dumps(event)


async def test_feedback_refusals_never_record_input_or_detail(clients, monkeypatch, posthog_events):
    token = clients.headers["X-Treg-Token"]

    async def refuse(caller, valid):
        raise mcp.feedback_app.Refused(429, "private-detail")

    monkeypatch.setattr(mcp.feedback_app, "feedback_from", refuse)
    async with paired_mcp_session() as client:
        for args in ({"category": "caller-value", "message": "private-message"},
                     {"category": "other", "message": "  "}):
            response = await _rpc(client, "tools/call", {"name": "feedback", "arguments": args}, token, path="/mcp/")
            assert response.status_code == 200
    assert await mcp.feedback("other", "private-message", _context(token)) == {"detail": "private-detail"}
    assert "detail" in await mcp.feedback("other", "private-message", _context())
    events = await posthog_events("mcp_feedback_called")
    assert [e["properties"]["outcome"] for e in events] == [
        "validation_error", "validation_error", "error", "missing_token"]
    assert events[0]["properties"]["category"] is None
    for private in ("caller-value", "private-message", "private-detail"):
        assert private not in json.dumps(events)


async def test_usage_capture_failure_preserves_the_answer(clients, monkeypatch, posthog_events):
    def fail(*args, **kwargs):
        raise RuntimeError("capture failed")

    monkeypatch.setattr(mcp, "_capture_mcp_event", fail)
    assert "balance_micro" in await mcp.balance(_context(clients.headers["X-Treg-Token"]))
    assert await mcp.resources_list(_context()) == mcp._need_token()


@pytest.mark.parametrize("path,endpoint,args,rule,slot,template,reason", [
    ("/mcp/", READ_ID, {"method": "POST"}, "method_mismatch", "other", False, False),
    ("/mcp/", "branddev.web.map", {}, "missing", "url", True, True),
    ("/mcp/", "branddev.web.map", {"params": {"private-field": "private-value"}},
     "undeclared", "url", True, True),
    ("/mcp/", "companyenrich.companies.similar", {"params": {"domains": ["private-value"]}},
     "move", "body", True, True),
    ("/mcp/", "apollo.people.phone.find", {"params": {"poll_only": "private-value"}},
     "undeclared", "query_only", True, False),
    ("/mcp/", "treg.people.email.find", {"headers": {"X-Treg-Route-Max-Cost": "private-value"}},
     "text", "headers", False, True),
    ("/mcp/v2/", "branddev.web.map", {"params": {"domain": "example.org", "maxLinks": "private-value"}},
     "enum", "url", True, True),
    ("/mcp/v2/", "perplexity.web.search",
     {"params": {"query": "private-value", "search_type": "web", "max_results": 99}},
     "range", "body", True, True),
])
async def test_parameter_recovery_matches_the_call_and_shown_hint(
    clients, monkeypatch, posthog_events, path, endpoint, args, rule, slot, template, reason,
):
    monkeypatch.setattr(get_settings(), "param_check", "refuse")
    token = clients.headers["X-Treg-Token"]
    team = await _team(clients)
    tool = "call"
    async with paired_mcp_session() as client:
        out = await _call_tool(client, tool, {"endpoint_id": endpoint, **args}, token, {"User-Agent": UA}, path=path)
    assert out["status"] == 400 and out["whose_error"] == "treg" and out["hint"]
    assert ("call_template" in out) is template
    captured, = await posthog_events(RECOVERY)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"], duration=False)
    ep = store.load().by_id[endpoint]
    assert p["tool"] == tool and p["call_ref"] == out["call_id"]
    if ep.get("kind") != "routed":
        called, = await posthog_events()
        assert p["call_ref"] == called["properties"]["call_ref"]
    assert (p["endpoint_id"], p["provider"], p["capability"]) == (ep["id"], ep["provider"], ep.get("capability"))
    assert p["error_code"] == ("method_mismatch" if rule == "method_mismatch" else "catalog_parameter_invalid")
    assert p["rule"] == rule and p["slot_kind"] == slot
    assert p["has_call_template"] is template and p["has_reason"] is reason
    for private in ("private-value", "private-field", "example.org", "poll_only", "maxLinks", "Nothing was charged", token):
        assert private not in json.dumps(captured)


@pytest.mark.parametrize("detail,rule,slot,template", [
    ({"error": "identity_incomplete", "variants": [["private-field"]]}, "identity_incomplete", "body", True),
    ({"error": "invalid_identity", "invalid": [{"field": "q", "type": "text", "value": "private-input"}]},
     "invalid_identity", "body", True),
    ({"error": "no_route_candidate", "identity_variant": ["private-field"], "dropped": []},
     "no_route_candidate", "body", False),
    ({"error": "route_cursor_invalid"}, "cursor", "body", False),
    ({"error": "route_paging_unsupported", "fields": ["offset"]}, "unsupported", "body", False),
    ({"error": "route_verify_unsupported"}, "unsupported", "headers", False),
    ({"error": "route_sponsored_unsupported"}, "unsupported", "headers", False),
    ({"error": "catalog_parameter_invalid", "constraint": {"parameter": "body.limit", "rule": "range"}},
     "range", "body", True),
])
async def test_routed_422_recovery_event(clients, monkeypatch, posthog_events, detail, rule, slot, template):
    headers = {"X-Treg-Error": "1", "X-Treg-Call-Id": CALL_ID, "X-Treg-Error-Code": "catalog_parameter_invalid"}
    body = {"detail": {**detail, "message": "private-message"}}
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(422, json=body, headers=headers))
    out = await mcp.call("treg.people.search", ctx=_context(clients.headers["X-Treg-Token"]))
    assert out["hint"] and out["body"] == body and ("call_template" in out) is template
    captured, = await posthog_events(RECOVERY)
    p = captured["properties"]
    assert p["error_code"] == detail["error"] and p["call_ref"] == CALL_ID
    assert p["rule"] == rule and p["slot_kind"] == slot
    assert p["has_call_template"] is template and p["has_reason"] is True
    assert "private-" not in json.dumps(captured)


async def test_routed_422_recovery_requires_fresh_unhandled_treg_refusal(clients, monkeypatch, posthog_events):
    endpoint = "treg.people.search"
    ctx = _context(clients.headers["X-Treg-Token"])
    error = {"X-Treg-Error": "1"}
    detail = {"error": "identity_incomplete", "variants": [["q"]]}
    for target, status, refusal, headers, hint in (
        (endpoint, 422, detail, {}, None),
        (endpoint, 422, detail, {**error, "X-Treg-Idempotent-Replay": "true"}, "stored answer"),
        (endpoint, 422, detail, {**error, "X-Treg-Review-Pending-Text": "prior hint"}, "prior hint"),
        (WRITE_ID, 422, {"error": "catalog_parameter_invalid", "parameter": "body.q"}, error, None),
        (endpoint, 503, {"error": "no_route_candidate"}, error, None),
        (endpoint, 422, {"error": "private-code"}, error, None),
        (endpoint, 422, [{"msg": "validation error"}], error, None),
    ):
        response = httpx.Response(status, json={"detail": refusal}, headers=headers)
        stub_mcp_calls(monkeypatch, lambda _, response=response: response)
        out = await mcp.call(target, ctx=ctx)
        assert out["body"]["detail"] == refusal and "call_template" not in out
        assert hint in out["hint"] if hint else "hint" not in out
    assert await posthog_events(RECOVERY) == []


async def test_recovery_omits_free_text_and_unrecognized_rules(clients, monkeypatch, posthog_events):
    detail = {"error": "catalog_parameter_invalid", "message": "private-prose",
              "constraint": {"parameter": "body.private-field", "rule": "private-rule"}}
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(400, json={"detail": detail}, headers={"X-Treg-Error": "1"}))
    ctx = _context(clients.headers["X-Treg-Token"])
    out = await mcp.call(WRITE_ID, params={"private-field": "private-value"}, ctx=ctx)
    assert "private-prose" in out["hint"] and out["body"]["detail"] == detail
    captured, = await posthog_events(RECOVERY)
    p = captured["properties"]
    assert p["rule"] == "other" and p["slot_kind"] == "body" and p["has_reason"] is True
    assert p["call_ref"] is None and "private-" not in json.dumps(captured)

    def fail(*args, **kwargs):
        raise RuntimeError("capture failed")

    monkeypatch.setattr(mcp, "_capture_mcp_event", fail)
    assert await mcp.call(WRITE_ID, params={"private-field": "private-value"}, ctx=ctx) == out


async def test_recovery_event_requires_fresh_treg_parameter_guidance(clients, monkeypatch, posthog_events):
    ctx = _context(clients.headers["X-Treg-Token"])
    error = {"X-Treg-Error": "1"}
    invalid = {"detail": {"error": "catalog_parameter_invalid", "missing": ["private-field"]}}
    for status, body, headers in (
        (402, {"detail": {"error": "route_max_cost"}}, error),
        (200, invalid, error),
        (400, invalid, {**error, "X-Treg-Idempotent-Replay": "true"}),
        (400, invalid, {}),
        (400, {"detail": {"error": "unrelated"}}, error),
    ):
        reply = httpx.Response(status, json=body, headers=headers)
        stub_mcp_calls(monkeypatch, lambda _, response=reply: response)
        out = await mcp.call(WRITE_ID, ctx=ctx)
        assert out["status"] == status
        if status == 402:
            assert "max_cost_usd" in out["hint"]
        elif out.get("replayed"):
            assert "stored answer" in out["hint"]
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(400, json=invalid, headers=error))
    media = await mcp.call_media(WRITE_ID, body={}, ctx=ctx)
    assert media.is_error and "hint" not in media.structured_content
    assert await posthog_events(RECOVERY) == []


@pytest.mark.parametrize(("kind", "drop", "status", "extra_headers"), [
    ("review", None, 200, {}),
    ("mark", None, 200, {"X-Treg-Hint-Text": "mark guidance"}),
    ("feedback", None, 200, {}),
    ("review", "replayed", 200, {"X-Treg-Idempotent-Replay": "true"}),
    ("review", "overflow", 200, {"X-Treg-Served-Via": "overflow:example"}),
    ("review", "upstream_failed", 200, {"X-Treg-Upstream-Failed": "caller-value"}),
    ("review", "openai_client", 200, {}),
    ("review", "non_2xx", 400, {}),
    ("review", "missing_call_id", 200, {}),
    ("mark", "missing_hint_text", 200, {}),
    ("custom", None, 200, {"X-Treg-Hint-Text": "custom guidance"}),
    ("custom", "missing_hint_text", 200, {}),
    ("caller-value", "unknown_kind", 200, {}),
    ("compare", "unknown_kind", 200, {}),
    (None, None, 200, {}),
])
async def test_hint_rendering(clients, monkeypatch, posthog_events, kind, drop, status, extra_headers):
    team = await _team(clients)
    token = clients.headers["X-Treg-Token"]
    ua = "codex-mcp-client/test" if drop == "openai_client" else UA
    headers = dict(extra_headers)
    if kind:
        headers["X-Treg-Hint"] = kind
    if drop != "missing_call_id":
        headers["X-Treg-Call-Id"] = CALL_ID

    def respond(request):
        assert request.url.path == f"/call/{READ_ID}"
        return httpx.Response(status, json={"upstream": "caller-value"}, headers=headers)

    stub_mcp_calls(monkeypatch, respond)
    async with paired_mcp_session() as client:
        result = await _call_tool(client, "call",
                                  {"endpoint_id": READ_ID}, token, {"User-Agent": ua},
                                  path="/mcp/")
    assert result["status"] == status
    events = await posthog_events(HINT)
    if kind is None:
        assert events == []
        return
    captured, = events
    p = _assert_event(captured, token,
                      auth_kind="identity", slug=team["slug"],
                      user_agent=ua[:100], duration=False)
    assert p["kind"] == ("other" if drop == "unknown_kind" else kind)
    assert p["call_ref"] == (None if drop == "missing_call_id" else CALL_ID) and "call_id" not in p
    assert p["rendered"] is (drop is None)
    assert p["reason"] == drop
    assert "caller-value" not in json.dumps(p)
    if drop is None:
        assert result["hint"]
        assert extra_headers.get("X-Treg-Hint-Text", "") in result["hint"]
    else:
        if drop not in ("replayed", "overflow", "upstream_failed"):
            assert "hint" not in result


def _assert_result_state(p, *, failure=None, status=None, stored=None, routed=None, reason=None):
    assert p["failure_kind"] == failure and p["http_status"] == status
    assert p["stored"] is stored and p["routed"] is routed and p["unavailable_reason"] == reason


async def test_call_result_list_and_page_outcomes(clients, shadow, posthog_events, monkeypatch):
    team = await _team(clients)
    row = await _large_call(clients, monkeypatch)
    call_id = row["call_ref"]
    token = clients.headers["X-Treg-Token"]
    first_limit = 20
    async with paired_mcp_session() as client:
        async def run(args, bearer=token):
            return await _call_tool(client, "call_result", args, bearer, {"User-Agent": UA}, path="/mcp/")

        listed = await run({"offset": 5, "max_chars": 7})
        assert any(call["call_id"] == call_id for call in listed["calls"])
        first = await run({"call_id": call_id, "max_chars": first_limit})
        assert first["page"]["next_offset"] == first_limit
        last = await run({"call_id": str(row["id"]), "offset": first_limit, "max_chars": RESULT_PAGE_MAX_CHARS + 100})
        assert last["page"]["next_offset"] is None
        assert (await run({"call_id": "../caller-value", "max_chars": 0}))["error"].startswith("call_id must be")
        assert (await run({"call_id": "missing-call", "max_chars": 0}))["error"] == "could not read the call"
        response = await _rpc(client, "tools/call", {"name": "call_result", "arguments": {}},
                              "dead-token", {"User-Agent": UA}, path="/mcp/")
        refusal = json.loads(response.json()["result"]["content"][0]["text"])
        assert "invalid or expired" in refusal["error"]
    assert (await mcp.call_result(_context()))["error"] == "not authenticated"

    cases = [
        ("list", "ok", False, None, None),
        ("read", "ok", False, True, first_limit),
        ("read", "ok", True, False, RESULT_PAGE_MAX_CHARS),
        ("read", "invalid_id", False, None, 1),
        ("read", "not_found", False, None, 1),
        ("list", "org_error", False, None, None),
        ("list", "missing_token", False, None, None),
    ]
    for i, (captured, expected) in enumerate(zip(await posthog_events(RESULT), cases, strict=True)):
        event_token, kind, slug = (token, "identity", team["slug"])
        if i == 5:
            event_token, kind, slug = "dead-token", "token", None
        elif i == 6:
            event_token, kind, slug = "", "anonymous", None
        p = _assert_event(captured, event_token, auth_kind=kind, slug=slug)
        assert tuple(p[key] for key in ("mode", "outcome", "paged", "has_more", "max_chars")) == expected
        if p["mode"] == "read" and p["outcome"] == "ok":
            _assert_result_state(p, stored=True, routed=False)
        else:
            _assert_result_state(p, failure="dead_key" if p["outcome"] == "org_error" else None)
        assert p["call_id"] == (call_id if i in (1, 2) else None)
        assert p["call_ref"] == p["call_id"]
        assert not p["has_download"] and p["files"] == 0 and p["file_indexes"] == p["file_classes"] == []
        assert "caller-value" not in json.dumps(p) and "missing-call" not in json.dumps(p)


@pytest.mark.parametrize(("tier", "note", "reason"), [
    ("routed", "The response is the served child call's raw provider answer.", None),
    ("routed", "No provider answer was linked to this routed call and no child calls are on file.", "not_linked"),
    ("routed", "not stored: the routed call was a miss and returned no linked provider answer", "routed_miss"),
    ("routed", call_history._pending_note("private-ref"), "pending"),
    ("platform", "hash-only: the provider's licence or the size cap did not allow keeping the bytes", "hash_only"),
])
async def test_call_result_storage_state_keeps_notes_private(clients, monkeypatch, posthog_events, tier, note, reason):
    token = clients.headers["X-Treg-Token"]
    body = {"call_ref": "matched", "stored": reason is None, "credential_tier": tier, "note": note}
    monkeypatch.setattr(mcp, "_call_history", AsyncMock(return_value=(200, body)))
    out = await mcp.call_result(_context(token), call_id="lookup")
    assert out["result"] == body and "unavailable_reason" not in out["result"]
    captured, = await posthog_events(RESULT)
    p = captured["properties"]
    assert p["outcome"] == "ok" and p["call_id"] == "matched"
    _assert_result_state(p, stored=reason is None, routed=tier == "routed", reason=reason)
    assert note not in json.dumps(p) and "private-ref" not in json.dumps(p)


async def test_call_result_member_refusal(clients, monkeypatch, posthog_events):
    monkeypatch.setattr(mcp, "_member", AsyncMock(side_effect=HTTPException(403, "private-detail")))
    out = await mcp.call_result(_context(clients.headers["X-Treg-Token"]), call_id="lookup")
    assert out == {"error": "could not read the call", "detail": "private-detail"}
    captured, = await posthog_events(RESULT)
    assert captured["properties"]["outcome"] == "error" and "private-detail" not in json.dumps(captured)
    _assert_result_state(captured["properties"], failure="member_forbidden", status=403)


@pytest.mark.parametrize(("reason", "failure"), [
    ("busy", "report_busy"),
    ("timeout", "report_timeout"),
    ("conflict", "report_conflict"),
    ("private-detail", "history_failed"),
])
async def test_call_result_report_busy(clients, monkeypatch, posthog_events, reason, failure):
    monkeypatch.setattr(call_history, "recent", AsyncMock(side_effect=db.ReportBusy(reason)))
    out = await mcp.call_result(_context(clients.headers["X-Treg-Token"]))
    assert out["detail"]["report_busy"] == reason
    captured, = await posthog_events(RESULT)
    assert captured["properties"]["outcome"] == "error" and "private-detail" not in json.dumps(captured)
    _assert_result_state(captured["properties"], failure=failure, status=429)


async def test_read_errors_keep_existing_results(clients, monkeypatch, posthog_events):
    team = await _team(clients)
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(mcp, "_call_history", AsyncMock(return_value=(503, {"detail": "caller-value"})))
    out = await mcp.call_result(_context(token), call_id="call-id")
    assert out == {"error": "could not read the call", "detail": {"detail": "caller-value"}}
    captured, = await posthog_events(RESULT)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"])
    _assert_result_state(p, failure="history_failed", status=503)
    assert p["call_id"] is None and p["outcome"] == "error" and "caller-value" not in json.dumps(p)


@pytest.mark.parametrize(("exc", "failure", "error", "component"), [
    (old_calls.OldCallsUnavailable(), "old_calls_unavailable", "old_calls_unavailable", None),
    (db.PoolTimeoutError(), "db_pool", "treg_saturated", "db_pool"),
    (asyncio.CancelledError(), "cancelled", None, None),
    (ConnectionError("caller-value"), "unexpected_exception", None, "mcp_tool"),
])
async def test_call_result_exceptions(clients, monkeypatch, posthog_events, exc, failure, error, component):
    team = await _team(clients)
    token = clients.headers["X-Treg-Token"]
    fault = Mock()
    monkeypatch.setattr(analytics, "capture_fault", fault)
    monkeypatch.setattr(mcp, "_call_history", AsyncMock(side_effect=exc))
    if error is None:
        with pytest.raises(type(exc)) as caught:
            await mcp.call_result(_context(token))
        assert caught.value is exc
    else:
        out = await mcp.call_result(_context(token))
        assert out.is_error and out.structured_content["error"] == error and out.structured_content["status"] == 503
    if component is None:
        fault.assert_not_called()
    else:
        fault.assert_called_once_with(exc, component=component)
    captured, = await posthog_events(RESULT)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"])
    _assert_result_state(p, failure=failure, status=503 if error else None)
    assert p["call_id"] is None
    assert p["outcome"] == "error" and "caller-value" not in json.dumps(p)


async def test_capture_failure_keeps_preflight_response(monkeypatch, posthog_events):
    def fail(*args, **kwargs):
        raise RuntimeError("capture failed")

    monkeypatch.setattr(analytics, "capture", fail)
    assert await mcp._call_impl(READ_ID) == mcp._need_token()


async def test_enabled_analytics_adds_no_queries_or_internal_requests(clients, monkeypatch, posthog_events):
    team = await _team(clients)
    token = session.make_identity(session.read_identity_claims(clients.headers["X-Treg-Token"])["uid"])
    pinned = clients.headers["X-Treg-Token"]
    # The first report creates the rate-limit row. Compare two updates to the same row.
    await mcp.feedback("pricing", "first report", _context(pinned))
    statements = []
    internal_paths = []
    send = httpx.AsyncClient.send

    def record_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def record_send(client, request, **kwargs):
        if request.url.host == "treg.internal":
            internal_paths.append(request.url.path)
        return await send(client, request, **kwargs)

    async with paired_mcp_session() as client:
        async def measure(tool, args, bearer):
            # Writes an earlier call left running are not this one's.
            await audit.drain()
            await api_keys.drain_last_used()
            statements.clear()
            internal_paths.clear()
            out = await _call_tool(client, tool, args, bearer, {"User-Agent": UA}, path="/mcp/")
            if tool == "feedback":
                assert out["status"] == "received"
                del out["feedback_id"]
            return out, len(statements), tuple(internal_paths)

        engines = {engine.sync_engine for engine in db._engines}
        monkeypatch.setattr(httpx.AsyncClient, "send", record_send)
        for engine in engines:
            event.listen(engine, "before_cursor_execute", record_sql)
        try:
            with monkeypatch.context() as listed:
                listed.setattr(get_settings(), "hub_enabled", False)
                reply = await _rpc(client, "tools/list", token=token, path="/mcp/")
                assert reply.json()["result"]["tools"] and not statements and not internal_paths
            for tool, args, bearer, reads in (
                ("call", {"endpoint_id": WRITE_ID + ":free?tag=caller-value", "data": {}}, token, False),
                ("call_media", {"endpoint_id": PRIVATE_ID, "query": {}}, token, False),
                ("call", {"endpoint_id": "../private-caller-path"}, token, False),
                ("call", {"endpoint_id": PRIVATE_ID}, "dead-token", None),
                ("call_result", {}, token, True),
                ("call_result", {"call_id": "missing-call"}, token, True),
                ("balance", {}, token, True),
                ("my_tools", {}, token, True),
                ("resources_list", {}, token, True),
                ("feedback", {"category": "pricing", "message": "private-message"}, pinned, True),
            ):
                with monkeypatch.context() as off:
                    off.setattr(get_settings(), "posthog_key", "")
                    baseline = await measure(tool, args, bearer)
                assert await measure(tool, args, bearer) == baseline
                _, query_count, paths = baseline
                assert paths == ()
                if reads is not None:
                    assert (query_count > 0) == reads
        finally:
            for engine in engines:
                event.remove(engine, "before_cursor_execute", record_sql)

    unknown, media, _, _ = await posthog_events(REFUSED)
    _assert_refusal(unknown["properties"], "unknown_argument", "call", WRITE_ID)
    assert unknown["properties"]["variant"] == "free" and "caller-value" not in json.dumps(unknown)
    _assert_refusal(media["properties"], "unknown_argument", "call_media")
    for item in await posthog_events(RESULT):
        assert item["properties"]["team"] == team["slug"] and "$groups" not in item["properties"]


async def test_balance_sampling_samples_only_ok_and_keeps_errors(clients, monkeypatch, posthog_events):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "mcp_balance_event_sample_percent", 0.0)
    ok = await mcp.balance(_context(token))
    assert "balance_usd" in ok
    missing = await mcp.balance(_context())
    assert "error" in missing
    with monkeypatch.context() as err:
        async def refuse(grant, slug):
            raise HTTPException(503, "unavailable")

        err.setattr(mcp, "_member", refuse)
        failed = await mcp.balance(_context(token))
        assert failed["error"] == "could not read the balance"

    monkeypatch.setattr(get_settings(), "mcp_balance_event_sample_percent", 10.0)
    draws = iter([0.05, 0.5])
    monkeypatch.setattr(analytics.random, "random", lambda: next(draws))
    assert "balance_usd" in await mcp.balance(_context(token))
    assert "balance_usd" in await mcp.balance(_context(token))

    events = await posthog_events("mcp_balance_called")
    assert [(e["properties"]["outcome"], e["properties"]["sample_weight"]) for e in events] == [
        ("missing_token", 1.0),
        ("error", 1.0),
        ("ok", 10.0),
    ]


@pytest.mark.parametrize(("kind", "draw", "weights"), [
    ("review", 0.05, [10.0]),
    ("review", 0.5, []),
    ("feedback", 0.05, [10.0]),
    ("feedback", 0.5, []),
])
async def test_rendered_routine_hints_are_sampled_while_still_shown(
    clients, monkeypatch, posthog_events, kind, draw, weights,
):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "hint_event_sample_percent", 10.0)
    monkeypatch.setattr(analytics.random, "random", lambda: draw)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(
        200, json={"ok": True}, headers={"X-Treg-Hint": kind, "X-Treg-Call-Id": CALL_ID},
    ))
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {"endpoint_id": READ_ID}, token, {"User-Agent": UA}, path="/mcp/")
    assert out["hint"]
    events = await posthog_events(HINT)
    assert [(e["properties"]["kind"], e["properties"]["sample_weight"]) for e in events] == (
        [(kind, w) for w in weights]
    )


async def test_non_routine_and_suppressed_hints_are_never_sampled_out(clients, monkeypatch, posthog_events):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "hint_event_sample_percent", 0.0)
    responses = iter([
        httpx.Response(200, json={"ok": True},
                       headers={"X-Treg-Hint": "mark", "X-Treg-Hint-Text": "mark text", "X-Treg-Call-Id": CALL_ID}),
        httpx.Response(200, json={"ok": True},
                       headers={"X-Treg-Hint": "custom", "X-Treg-Hint-Text": "custom text", "X-Treg-Call-Id": CALL_ID}),
        httpx.Response(400, json={"error": "bad"},
                       headers={"X-Treg-Hint": "review", "X-Treg-Call-Id": CALL_ID}),
    ])
    stub_mcp_calls(monkeypatch, lambda _: next(responses))
    async with paired_mcp_session() as client:
        mark_out = await _call_tool(client, "call", {"endpoint_id": READ_ID}, token, {"User-Agent": UA}, path="/mcp/")
        custom_out = await _call_tool(client, "call", {"endpoint_id": READ_ID}, token, {"User-Agent": UA}, path="/mcp/")
        suppressed_out = await _call_tool(client, "call", {"endpoint_id": READ_ID}, token, {"User-Agent": UA}, path="/mcp/")
    assert "mark text" in mark_out["hint"] and "custom text" in custom_out["hint"]
    assert "hint" not in suppressed_out
    events = await posthog_events(HINT)
    assert [(e["properties"]["kind"], e["properties"]["rendered"], e["properties"]["sample_weight"])
            for e in events] == [
        ("mark", True, 1.0),
        ("custom", True, 1.0),
        ("review", False, 1.0),
    ]
