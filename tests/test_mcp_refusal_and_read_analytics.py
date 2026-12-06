"""MCP refusal, invitation, and read events at their public tool boundaries."""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event

from test_archive import _large_call, platform_on as platform_on, shadow as shadow
from test_compare import _compare_on, _seed
from test_mcp_directory import _call_tool, _rpc, paired_mcp_session

from treg import analytics, mcp
from treg.api import RESULT_PAGE_MAX_CHARS
from treg.application import search_experiment
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.identity import mcp_oauth, session
from treg.infra import db

REFUSED = "mcp_call_refused"
HINT = "mcp_hint_rendered"
COMPARE = "mcp_compare_called"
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


def _access(token, org_id, *, version="v1", scope="treg:catalog"):
    if version == "v2":
        scope += " treg:directory"
    return mcp_oauth.make_access_token(
        user_id=session.read_identity_claims(token)["uid"], org_id=org_id,
        audience=mcp_oauth.mcp_resource_url(version), scope=scope,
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
    assert captured["distinct_id"] == (search_experiment.caller_key(token) or "anonymous")
    assert p["mcp_caller"] == mcp._mcp_caller_id(token)
    assert p.get("$groups") == ({"team": slug} if slug else None)
    assert p["mcp_user_agent"] == user_agent
    assert p["mcp_client"] == client
    if duration:
        assert type(p["duration_ms"]) is int and p["duration_ms"] >= 0
    else:
        assert p["duration_ms"] is None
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


@pytest.mark.parametrize(("path", "version", "tool", "surface", "scopes"), [
    ("/mcp/", "v1", "call", mcp._TEAM_SURFACE, mcp._V1_TOOL_SCOPES),
    ("/mcp/v2/", "v2", "catalog_call_read", mcp._DIRECTORY_SURFACE, mcp._V2_TOOL_SCOPES),
])
async def test_scope_refused_once_per_request(clients, posthog_events, path, version, tool, surface, scopes):
    team = await _team(clients)
    token = _access(clients.headers["X-Treg-Token"], team["org_id"], version=version)
    params = {"name": tool, "arguments": {"endpoint_id": READ_ID + "?secret=caller-value"}}
    async with paired_mcp_session() as client:
        response = await _rpc(client, "tools/call", params, token, {"User-Agent": UA}, path=path)
        other = await _rpc(client, "tools/call", {"name": "balance", "arguments": {}},
                           token, {"User-Agent": UA}, path=path)
    assert response.status_code == other.status_code == 403
    assert response.json()["error"] == "insufficient_scope"
    assert 'error="insufficient_scope"' in response.headers["WWW-Authenticate"]
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, source=surface.event_source, auth_kind="oauth")
    _assert_refusal(p, "insufficient_scope", tool, endpoint=READ_ID)
    assert "caller-value" not in json.dumps(p)

    async def unexpected(_ctx):
        pytest.fail("scope refusal reached the tool")

    ctx = _context(token, name="é" + "n" * 70)
    request = SimpleNamespace(method="tools/call", params=params, request=ctx, session=ctx.session)
    direct = await mcp._OAuthScopeGate(scopes, surface)(request, unexpected)
    assert direct.is_error and direct.structured_content["error"] == "insufficient_scope"
    prior, captured = await posthog_events(REFUSED)
    _assert_refusal(prior["properties"], "insufficient_scope", tool, endpoint=READ_ID)
    p = _assert_event(captured, token, source=surface.event_source, auth_kind="oauth", client="n" * 64)
    _assert_refusal(p, "insufficient_scope", tool, endpoint=READ_ID)


@pytest.mark.parametrize(("path", "source", "tool"), [
    ("/mcp/", "mcp", "call"),
    ("/mcp/v2/", "claude-connector", "catalog_call_read"),
])
@pytest.mark.parametrize(("arguments", "failure", "private"), [
    ({"data": {"secret-field": "caller-value"}}, "unknown_argument", "data"),
    ({"params": "not-a-dict"}, "invalid_arguments", "not-a-dict"),
])
async def test_argument_refusals(clients, posthog_events, path, source, tool, arguments, failure, private):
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
    p = _assert_event(captured, token, source=source, auth_kind="identity", slug=team["slug"])
    _assert_refusal(p, failure, tool)
    payload = json.dumps(p)
    assert private not in payload and PRIVATE_ID not in payload


@pytest.mark.parametrize(("failure", "raw_id", "kw", "endpoint"), [
    ("missing_token", READ_ID, {}, READ_ID),
    ("end_user_unsupported", READ_ID, {}, READ_ID),
    ("unsafe_endpoint_id", "%2e%2e/private-caller-path", {}, None),
    ("unknown_endpoint", "exa.web.search.deepp", {}, None),
    ("wrong_method_tool", WRITE_ID, {"method": "POST"}, WRITE_ID),
    ("body_params_conflict", WRITE_ID, {"method": "POST", "params": {}, "body": {}}, WRITE_ID),
    ("query_params_conflict", READ_ID, {"params": {}, "query": {}}, READ_ID),
    ("missing_token", READ_ID + "?tag=caller-value", {}, READ_ID),
    ("query_params_list", READ_ID, {"params": []}, READ_ID),
    ("multipart_conflict", WRITE_ID, {"method": "POST", "form": {}, "body": {}}, WRITE_ID),
    ("invalid_max_cost", WRITE_ID, {"max_cost_usd": -1}, WRITE_ID),
    ("max_cost_conflict", READ_ID, {"max_cost_usd": 1.0, "headers": {"X-Treg-Route-Max-Cost": "2"}}, READ_ID),
    ("query_params_conflict", PRIVATE_ID, {"params": {}, "query": {}}, None),
])
async def test_call_preflight_refusals(monkeypatch, posthog_events, failure, raw_id, kw, endpoint):
    def must_not_call_api(*args, **kwargs):
        pytest.fail("refusal opened the in-process client")

    monkeypatch.setattr(mcp, "_api", must_not_call_api)
    token = "" if failure == "missing_token" else "opaque-test-token"
    directory = failure in ("end_user_unsupported", "wrong_method_tool")
    surface = mcp._DIRECTORY_SURFACE if directory else mcp._TEAM_SURFACE
    ctx = _context(token, headers={"X-Treg-End-User": "caller-value"} if failure == "end_user_unsupported" else {})
    result = await mcp._call_impl(raw_id, ctx=ctx, catalog_only=directory, surface=surface,
                                  allowed_methods=mcp._DIRECTORY_READ_METHODS if directory else None, **kw)
    assert "error" in result
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token, source=surface.event_source, auth_kind="token" if token else "anonymous")
    count = len(result["did_you_mean"]) if failure == "unknown_endpoint" else None
    _assert_refusal(p, failure, "catalog_call_read" if directory else "call", endpoint, count)
    if failure == "unknown_endpoint":
        assert count > 0
    assert "caller-value" not in json.dumps(p)
    if endpoint is None:
        assert raw_id not in json.dumps(p)


async def test_hidden_platform_and_directory_write(clients, posthog_events):
    ep = next(row for row in store.load().endpoints if mcp._DIRECTORY_SURFACE.hides(row))
    token = clients.headers["X-Treg-Token"]
    team = await _team(clients)
    async with paired_mcp_session() as client:
        hidden = await _call_tool(client, "catalog_call_read", {"endpoint_id": ep["id"]}, token,
                                  {"User-Agent": UA})
        wrong_method = await _call_tool(client, "catalog_call_write", {"endpoint_id": READ_ID}, token,
                                        {"User-Agent": UA})
    assert mcp._DIRECTORY_HIDDEN_NOTE in hidden["error"]
    assert wrong_method["error"].endswith("POST, PUT, PATCH or DELETE endpoints")
    hidden_event, wrong_event = await posthog_events(REFUSED)
    for captured, failure, endpoint, tool in (
        (hidden_event, "hidden_platform", ep["id"], "catalog_call_read"),
        (wrong_event, "wrong_method_tool", READ_ID, "catalog_call_write"),
    ):
        p = _assert_event(captured, token, source="claude-connector", auth_kind="identity", slug=team["slug"])
        _assert_refusal(p, failure, tool, endpoint)


@pytest.mark.parametrize(("failure", "pinned", "me", "orgs"), [
    ("dead_key", None, (401, {}), (401, {})),
    ("team_unavailable", "missing-team", None, (200, [])),
    ("no_teams", None, (200, {}), (200, [])),
    ("ambiguous_team", None, (200, {}), (200, [{"slug": "first-team"}, {"slug": "second-team"}])),
    ("org_lookup_failed", None, (200, {}), (503, {"detail": "caller-value"})),
])
async def test_org_refusals(monkeypatch, posthog_events, failure, pinned, me, orgs):
    async def respond(request):
        status, body = {"/auth/me": me, "/orgs": orgs}[request.url.path]
        return httpx.Response(status, json=body)

    @asynccontextmanager
    async def api(*args, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=mcp._INTERNAL_BASE,
                                     headers={"X-Treg-Org": pinned} if pinned else {}) as client:
            yield client

    monkeypatch.setattr(mcp, "_api", api)
    token = "opaque-test-token"
    result = await mcp._call_impl(PRIVATE_ID, ctx=_context(token), catalog_only=False,
                                  surface=mcp._TEAM_SURFACE, allowed_methods=None)
    assert "error" in result
    captured, = await posthog_events(REFUSED)
    p = _assert_event(captured, token)
    _assert_refusal(p, failure, "call")
    for private in (PRIVATE_ID, "first-team", "second-team", "missing-team", "caller-value"):
        assert private not in json.dumps(p)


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
    result = await mcp._call_impl(WRITE_ID, ctx=_context(token), uploads=uploads,
                                  surface=mcp._TEAM_SURFACE, catalog_only=False, allowed_methods=None)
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
            await mcp._call_impl(INVALID_URL, ctx=_context(token), catalog_only=False,
                                 surface=mcp._TEAM_SURFACE, allowed_methods=None)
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


async def test_media_preflight_and_sdk_validation(clients, posthog_events):
    async def media(token, endpoint_id):
        return await mcp._call_media_impl(endpoint_id, body={}, headers=None, idempotency_key=None,
                                          ctx=_context(token), catalog_only=False, surface=mcp._TEAM_SURFACE)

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
    assert "invalid or expired" in dead.json()["result"]["structuredContent"]["error"]
    invalid_result = invalid.json()["result"]
    assert invalid_result["isError"] and "structuredContent" not in invalid_result

    events = await posthog_events(REFUSED)
    assert [item["properties"]["failure_kind"] for item in events] == [
        "missing_token", "unsafe_endpoint_id", "dead_key", "invalid_arguments",
    ]
    assert all(item["properties"]["tool"] == "call_media" for item in events)
    assert PRIVATE_ID not in json.dumps(events)


async def test_disabled_capture_does_not_inspect_auth_or_catalog(monkeypatch):
    monkeypatch.setattr(get_settings(), "posthog_key", "")

    def unexpected(*args, **kwargs):
        pytest.fail("disabled capture inspected attribution or the catalog")

    monkeypatch.setattr(mcp, "_auth_kind", unexpected)
    monkeypatch.setattr(mcp, "_mcp_caller_id", unexpected)
    monkeypatch.setattr(store, "load", unexpected)
    monkeypatch.setattr(analytics, "capture", unexpected)
    ctx = _context()
    refusal = await mcp._call_impl(READ_ID, ctx=ctx, catalog_only=False,
                                   allowed_methods=None, surface=mcp._TEAM_SURFACE)
    result = await mcp.call_result(ctx)
    assert refusal == result == mcp._need_token()


def _intercept_internal(monkeypatch, handler):
    original = httpx.ASGITransport.handle_async_request

    async def dispatch(transport, request):
        if request.url.host == "treg.internal":
            if response := await handler(request):
                return response
        return await original(transport, request)

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", dispatch)


@pytest.mark.parametrize(("kind", "drop", "status", "extra_headers"), [
    ("review", None, 200, {}),
    ("mark", None, 200, {"X-Treg-Hint-Text": "mark guidance"}),
    ("feedback", None, 200, {}),
    ("compare", None, 200, {}),
    ("review", "replayed", 200, {"X-Treg-Idempotent-Replay": "true"}),
    ("review", "overflow", 200, {"X-Treg-Served-Via": "overflow:example"}),
    ("review", "upstream_failed", 200, {"X-Treg-Upstream-Failed": "caller-value"}),
    ("review", "openai_client", 200, {}),
    ("compare", "compare_empty", 200, {}),
    ("compare", "compare_scope_skipped", 200, {}),
    ("compare", "compare_timeout", 200, {}),
    ("compare", "compare_error", 200, {}),
    ("review", "non_2xx", 400, {}),
    ("review", "invites_disabled", 200, {}),
    ("review", "missing_call_id", 200, {}),
    ("mark", "missing_hint_text", 200, {}),
    ("caller-value", "unknown_kind", 200, {}),
    (None, None, 200, {}),
])
async def test_hint_rendering(clients, monkeypatch, posthog_events, kind, drop, status, extra_headers):
    team = await _team(clients)
    token = clients.headers["X-Treg-Token"]
    directory = drop == "invites_disabled"
    oauth = drop == "compare_scope_skipped"
    if oauth:
        token = _access(token, team["org_id"], scope="treg:call")
    if kind == "compare":
        _compare_on(monkeypatch)
    if kind == "compare" and drop is None:
        pair = await _seed(team["org_id"], first="a", call_ref="waiting-pair")
    ua = "codex-mcp-client/test" if drop == "openai_client" else UA
    headers = dict(extra_headers)
    if kind:
        headers["X-Treg-Hint"] = kind
    if drop != "missing_call_id":
        headers["X-Treg-Call-Id"] = CALL_ID

    async def respond(request):
        if request.url.path in (f"/call/{READ_ID}", f"/catalog/call/{READ_ID}"):
            return httpx.Response(status, json={"upstream": "caller-value"}, headers=headers)
        if request.url.path == "/comparisons/next":
            if drop == "compare_timeout":
                await asyncio.Event().wait()
            if drop == "compare_scope_skipped":
                pytest.fail("call-only OAuth token tried to read a pair")
            if drop == "compare_error":
                return httpx.Response(503)
        return None

    _intercept_internal(monkeypatch, respond)
    if drop == "compare_timeout":
        monkeypatch.setattr(mcp, "INLINE_READ_TIMEOUT_S", 0.02)
    async with paired_mcp_session() as client:
        result = await _call_tool(client, "catalog_call_read" if directory else "call",
                                  {"endpoint_id": READ_ID}, token, {"User-Agent": ua},
                                  path="/mcp/v2/" if directory else "/mcp/")
    assert result["status"] == status
    events = await posthog_events(HINT)
    if kind is None:
        assert events == []
        return
    captured, = events
    p = _assert_event(captured, token, source="claude-connector" if directory else "mcp",
                      auth_kind="oauth" if oauth else "identity", slug=team["slug"],
                      user_agent=ua[:100], duration=kind == "compare")
    assert p["kind"] == ("other" if drop == "unknown_kind" else kind)
    assert p["call_id"] == (None if drop == "missing_call_id" else CALL_ID)
    assert p["rendered"] is (drop is None)
    assert p["reason"] == drop
    assert "caller-value" not in json.dumps(p)
    if drop is None:
        assert result["hint"]
        if kind == "compare":
            assert result["compare"]["comparison_id"] == pair
    else:
        assert "compare" not in result
        if drop not in ("replayed", "overflow", "upstream_failed"):
            assert "hint" not in result


async def test_compare_read_and_vote_outcomes(clients, monkeypatch, posthog_events):
    _compare_on(monkeypatch)
    team = await _team(clients)
    cid = await _seed(team["org_id"], first="b", call_ref="explicit-pair")
    token = clients.headers["X-Treg-Token"]
    cases = [
        ({}, "ok", "read", "ok", None),
        ({"choice": "1"}, "error", "submit", "missing_id", "1"),
        ({"choice": "2", "comparison_id": cid, "reason": "private-vote-prose"}, "received", "submit", "ok", "2"),
        ({"choice": "tie", "comparison_id": cid}, "already_received", "submit", "already_received", "tie"),
        ({"choice": "1", "comparison_id": cid + 1}, None, "submit", "not_found", "1"),
        ({}, "none", "read", "empty", None),
    ]
    async with paired_mcp_session() as client:
        async def run(args, bearer):
            return await _call_tool(client, "compare", args, bearer, {"User-Agent": UA}, path="/mcp/")

        for args, status, *_ in cases:
            result = await run(args, token)
            # Reading a pair returns the pair itself, with no status wrapper.
            if status == "ok":
                assert result["comparison_id"] == cid
            else:
                assert result.get("status") == status
        assert (await run({}, "dead-token"))["status"] == "error"
        assert (await run({"choice": "both_bad"}, "dead-token"))["status"] == "error"
    captured = await posthog_events(COMPARE)
    assert len(captured) == len(cases) + 2
    for item, (_, _, mode, outcome, choice) in zip(captured[:len(cases)], cases, strict=True):
        p = _assert_event(item, token, auth_kind="identity", slug=team["slug"])
        assert (p["mode"], p["outcome"], p["choice"]) == (mode, outcome, choice)
        assert "private-vote-prose" not in json.dumps(p)
    for item, mode, choice in zip(captured[len(cases):], ("read", "submit"), (None, "both_bad"), strict=True):
        p = _assert_event(item, "dead-token")
        assert (p["mode"], p["outcome"], p["choice"]) == (mode, "org_error", choice)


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
        last = await run({"call_id": call_id, "offset": first_limit, "max_chars": RESULT_PAGE_MAX_CHARS + 100})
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
        assert "caller-value" not in json.dumps(p) and call_id not in json.dumps(p)


@pytest.mark.parametrize(("tool", "args", "path", "raises"), [
    ("compare", {}, "/comparisons/next", False),
    ("compare", {"choice": "1", "comparison_id": 1}, "/comparisons", True),
    ("call_result", {}, "/calls", True),
    ("call_result", {"call_id": "call-id"}, "/calls/call-id/result", False),
])
async def test_read_errors_keep_existing_results(clients, monkeypatch, posthog_events, tool, args, path, raises):
    team = await _team(clients)
    token = clients.headers["X-Treg-Token"]

    async def respond(request):
        if request.url.path == path:
            if raises:
                raise httpx.ConnectError("caller-value")
            return httpx.Response(503, json={"detail": "caller-value"})
        return None

    _intercept_internal(monkeypatch, respond)
    fn = mcp.compare if tool == "compare" else mcp.call_result
    if raises:
        with pytest.raises(httpx.ConnectError):
            await fn(_context(token), **args)
    else:
        out = await fn(_context(token), **args)
        assert "caller-value" in json.dumps(out)
    captured, = await posthog_events(COMPARE if tool == "compare" else RESULT)
    p = _assert_event(captured, token, auth_kind="identity", slug=team["slug"])
    assert p["outcome"] == "error" and "caller-value" not in json.dumps(p)


async def test_capture_failure_keeps_preflight_response(monkeypatch, posthog_events):
    def fail(*args, **kwargs):
        raise RuntimeError("capture failed")

    monkeypatch.setattr(analytics, "capture", fail)
    assert await mcp._call_impl(READ_ID, catalog_only=False, allowed_methods=None,
                                surface=mcp._TEAM_SURFACE) == mcp._need_token()


async def test_enabled_analytics_adds_no_queries_or_internal_requests(clients, monkeypatch, posthog_events):
    _compare_on(monkeypatch)
    team = await _team(clients)
    await _seed(team["org_id"], first="a", call_ref="budget-pair")
    token = session.make_identity(session.read_identity_claims(clients.headers["X-Treg-Token"])["uid"])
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
            statements.clear()
            internal_paths.clear()
            out = await _call_tool(client, tool, args, bearer, {"User-Agent": UA}, path="/mcp/")
            return out, len(statements), tuple(internal_paths)

        engines = {engine.sync_engine for engine in db._engines}
        monkeypatch.setattr(httpx.AsyncClient, "send", record_send)
        for engine in engines:
            event.listen(engine, "before_cursor_execute", record_sql)
        try:
            for tool, args, bearer, expected_path in (
                ("call", {"endpoint_id": "../private-caller-path"}, token, None),
                ("call", {"endpoint_id": PRIVATE_ID}, "dead-token", "/orgs"),
                ("compare", {}, token, "/comparisons/next"),
                ("call_result", {}, token, "/calls"),
                ("call_result", {"call_id": "missing-call"}, token, "/calls/missing-call/result"),
            ):
                with monkeypatch.context() as off:
                    off.setattr(get_settings(), "posthog_key", "")
                    baseline = await measure(tool, args, bearer)
                assert await measure(tool, args, bearer) == baseline
                _, query_count, paths = baseline
                if expected_path is None:
                    assert query_count == 0 and paths == ()
                else:
                    assert "/auth/me" in paths and paths[-1] == expected_path
                    if bearer == token:
                        assert query_count > 0
        finally:
            for engine in engines:
                event.remove(engine, "before_cursor_execute", record_sql)

    assert len(await posthog_events(REFUSED)) == 2
    compare_event, = await posthog_events(COMPARE)
    assert compare_event["properties"]["outcome"] == "ok"
    for item in [compare_event, *(await posthog_events(RESULT))]:
        assert item["properties"]["$groups"] == {"team": team["slug"]}
