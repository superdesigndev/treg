"""Catalog inspection telemetry through the MCP transport and PostHog's batch queue."""
from __future__ import annotations

import json

import httpx
import jsonschema
import pytest
from sqlalchemy import event

from conftest import mcp_text_result, seed_teams, verified_signup
from test_mcp_directory import _rpc, paired_mcp_session

from treg import analytics, mcp
from treg.api import app
from treg.application import callers, search_experiment
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.identity import mcp_oauth, session
from treg.infra import db
from treg.models import HubListing, HubTool
from treg.timeutil import utcnow_naive

EVENT = "catalog_get_called"
DIRECT_ID = "exa.web.search.deep"
CHILD_ID = "hunter.people.email.find"
ROUTED_ID = "treg.people.email.find"
LEGACY_UA = "legacy-mcp/" + "u" * 100
MODERN_NAME = "modern-mcp-" + "n" * 64


async def _tool(client, path, token, name, arguments, *, modern=False):
    params = {"name": name, "arguments": arguments}
    headers = {"User-Agent": LEGACY_UA}
    if modern:
        version = "2026-07-28"
        headers.update({"MCP-Protocol-Version": version, "MCP-Method": "tools/call", "MCP-Name": name})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "é" + MODERN_NAME, "version": "1"},
        }
    else:
        await _rpc(client, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "initialize-only", "version": "1"},
        }, token, headers, path=path)
    response = await _rpc(client, "tools/call", params, token, headers, path=path)
    assert response.status_code == 200, response.text
    payload = response.json()
    result = payload.get("result") or {}
    assert not result.get("isError") and "structuredContent" in result, response.text
    return mcp_text_result(name, payload), result["structuredContent"]


async def _get(client, token, endpoint_id, *, path="/mcp/", modern=False):
    return await _tool(client, path, token, "catalog_get", {"endpoint_id": endpoint_id}, modern=modern)


async def _schema(path):
    server = mcp.mcp if path == "/mcp/" else mcp.directory_mcp
    return next(tool.output_schema for tool in await server.list_tools() if tool.name == "catalog_get")


async def _props(posthog_events):
    (captured,) = await posthog_events(EVENT)
    return captured["properties"]


async def _warm_catalog(clients, endpoint_id):
    response = await clients.get(f"/catalog/endpoints/{endpoint_id}")
    assert response.status_code == 200, response.text
    await app.state.endpoint_observation_reader.wait_for_idle()


@pytest.mark.parametrize("path,source", [("/mcp/", "mcp"), ("/mcp/v2/", "claude-connector")])
@pytest.mark.parametrize("endpoint_id,alternative", [(DIRECT_ID, False), (CHILD_ID, True)])
async def test_direct_catalog_get(clients, posthog_events, path, source, endpoint_id, alternative):
    token = clients.headers["X-Treg-Token"]
    await _warm_catalog(clients, endpoint_id)
    async with paired_mcp_session() as client:
        legacy, structured = await _get(client, token, endpoint_id, path=path)
        modern, modern_structured = await _get(client, token, endpoint_id, path=path, modern=True)
    schema = await _schema(path)
    jsonschema.validate(structured, schema)
    jsonschema.validate(modern_structured, schema)
    assert legacy == modern
    assert legacy["endpoint"]["id"] == endpoint_id

    events = await posthog_events(EVENT)
    assert len(events) == 2
    ep = store.load().by_id[endpoint_id]
    for captured, host in zip(events, (None, MODERN_NAME[:64]), strict=True):
        props = captured["properties"].copy()
        assert props.pop("$lib") == "treg-server"
        for key in ("$groups", "build", "archive_config"):
            props.pop(key, None)
        duration = props.pop("duration_ms")
        assert type(duration) is int and duration >= 0
        assert props == {
            "source": source, "mcp_client": host, "mcp_user_agent": LEGACY_UA[:100],
            "mcp_caller": search_experiment.caller_key(token),
            "$process_person_profile": False, "$geoip_disable": True,
            "auth_kind": "identity", "outcome": "ok", "status_code": 200,
            "endpoint_id": endpoint_id, "capability": ep["capability"], "provider": ep["provider"],
            "kind": ep["kind"], "hub_listed": None, "has_routed_alternative": alternative,
            "siblings_count": len(legacy["siblings"]), "routing_plan_count": None,
            "did_you_mean_count": None, "response_bytes": len(
                json.dumps(legacy, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
            ),
        }


async def test_routed_catalog_get(clients, posthog_events):
    async with paired_mcp_session() as client:
        out, _ = await _get(client, clients.headers["X-Treg-Token"], ROUTED_ID)
    assert "siblings" not in out
    plan_count = len(out["routing"]["plan"])
    assert plan_count > 0
    props = await _props(posthog_events)
    assert props["endpoint_id"] == ROUTED_ID
    assert props["kind"] == "routed" and props["provider"] == "treg"
    assert props["has_routed_alternative"] is False
    assert props["siblings_count"] == 0 and props["routing_plan_count"] == plan_count


@pytest.mark.parametrize("listed,limited,capability", [
    (False, False, None),
    (True, False, "people.email.find"),
    (True, True, "people.email.find"),
    (True, False, "retired.capability"),
])
async def test_hub_catalog_get(clients, monkeypatch, posthog_events, listed, limited, capability):
    token = clients.headers["X-Treg-Token"]
    (reader,) = (await clients.get("/orgs")).json()
    maker_id = reader["org_id"] + 1
    await seed_teams(maker_id)
    maker_slug = f"seeded-team-{maker_id}"
    tool_id = f"{maker_slug}.enrich"
    async with db.session_maker() as sql:
        sql.add(HubTool(org_id=maker_id, tool_id=tool_id, name="enrich", kind="steps",
                        status="live", summary="Find a work email"))
        if listed:
            sql.add(HubListing(org_id=maker_id, tool_id=tool_id, state="approved",
                               decided_at=utcnow_naive(), capability=capability))
        await sql.commit()
    settings = get_settings()
    monkeypatch.setattr(settings, "hub_enabled", True)
    if limited:
        monkeypatch.setattr(settings, "hub_teams", reader["slug"])

    versioned_id = f"{tool_id}@1"
    async with paired_mcp_session() as client:
        out, _ = await _get(client, token, versioned_id)
    assert out["endpoint"]["id"] == tool_id and out["endpoint"]["version"] == 1
    props = await _props(posthog_events)
    public = listed and not limited
    assert props["provider"] == props["kind"] == "hub"
    assert props["hub_listed"] is public
    assert props["endpoint_id"] == (tool_id if public else None)
    assert props["capability"] == (capability if capability == "people.email.find" else None)
    assert props["has_routed_alternative"] is (capability == "people.email.find")
    captured = json.dumps(props)
    assert versioned_id not in captured
    if not public:
        assert maker_slug not in captured


async def test_unknown_catalog_inputs_only_record_suggestion_counts(clients, posthog_events):
    cases = [
        ("lusha.companies-signals", 404, True),
        ("person+test@example.invalid", 404, False),
        ("dirty endpoint!", None, False),
        ("token=synthetic-secret", None, False),
        ("https://example.invalid/tools", None, False),
        ("Person <person@example.invalid>", None, False),
        ("../../orgs/1/balance", None, False),
    ]
    suggestion_counts = []
    async with paired_mcp_session() as client:
        for endpoint_id, _, has_suggestions in cases:
            out, _ = await _get(client, clients.headers["X-Treg-Token"], endpoint_id)
            assert bool(out["did_you_mean"]) is has_suggestions
            suggestion_counts.append(len(out["did_you_mean"]))
    events = await posthog_events(EVENT)
    for captured, (_, status, _), count in zip(events, cases, suggestion_counts, strict=True):
        props = captured["properties"]
        assert props["outcome"] == "unknown" and props["status_code"] == status
        assert props["did_you_mean_count"] == count
        for key in ("endpoint_id", "provider", "kind", "capability", "has_routed_alternative",
                    "hub_listed", "siblings_count", "routing_plan_count"):
            assert props[key] is None
    assert all(endpoint_id not in json.dumps(events) for endpoint_id, _, _ in cases)


async def test_hidden_catalog_get_keeps_signed_in_attribution(clients, posthog_events):
    ep = next(row for row in store.load().endpoints if mcp._DIRECTORY_SURFACE.hides(row))
    token = clients.headers["X-Treg-Token"]
    (team,) = (await clients.get("/orgs")).json()
    async with paired_mcp_session() as client:
        out, _ = await _get(client, token, ep["id"], path="/mcp/v2/")
    assert mcp._DIRECTORY_HIDDEN_NOTE in out["error"]
    (captured,) = await posthog_events(EVENT)
    props = captured["properties"]
    assert captured["distinct_id"] == search_experiment.caller_key(token)
    assert props["$groups"] == {"team": team["slug"]}
    assert props["auth_kind"] == "identity" and props["mcp_user_agent"] == LEGACY_UA[:100]
    assert props["outcome"] == "hidden" and props["status_code"] is None
    assert props["source"] == "claude-connector" and props["endpoint_id"] == ep["id"]


async def test_paused_catalog_get(clients, monkeypatch, posthog_events):
    monkeypatch.setattr(get_settings(), "paused_providers", "exa")
    async with paired_mcp_session() as client:
        out, _ = await _get(client, clients.headers["X-Treg-Token"], DIRECT_ID)
    assert out["error"] == "provider_paused"
    props = await _props(posthog_events)
    assert props["outcome"] == "paused" and props["status_code"] is None
    assert props["endpoint_id"] == DIRECT_ID and props["provider"] == "exa"


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
@pytest.mark.parametrize("endpoint_id,expected_id", [(DIRECT_ID, DIRECT_ID), ("unknown-service.tool", None)])
async def test_catalog_get_internal_error(clients, monkeypatch, posthog_events, path, endpoint_id, expected_id):
    original = httpx.ASGITransport.handle_async_request

    async def respond(transport, request):
        if request.url.host == "treg.internal":
            assert request.url.path == f"/catalog/endpoints/{endpoint_id}"
            return httpx.Response(503, json={"detail": {"error": "unavailable", "message": "Please retry.",
                                                      "endpoint_id": endpoint_id}})
        return await original(transport, request)

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", respond)
    async with paired_mcp_session() as client:
        out, structured = await _get(client, clients.headers["X-Treg-Token"], endpoint_id, path=path)
    jsonschema.validate(structured, await _schema(path))
    assert out == {"error": "unavailable", "detail": "Please retry."}
    props = await _props(posthog_events)
    assert props["outcome"] == "error" and props["status_code"] == 503
    assert props["endpoint_id"] == expected_id
    if expected_id is None:
        assert endpoint_id not in json.dumps(await posthog_events(EVENT))


@pytest.mark.parametrize("auth_kind", ["identity", "oauth", "token", "anonymous"])
async def test_auth_and_query_budget(clients, monkeypatch, posthog_events, auth_kind):
    account = (await verified_signup(clients, json={"email": "catalog-reader@example.test"})).json()
    await _warm_catalog(clients, DIRECT_ID)
    tokens = {
        "identity": account["token"],
        "oauth": mcp_oauth.make_access_token(user_id=account["id"], org_id=account["org_id"],
                                            audience=mcp_oauth.mcp_resource_url("v1"), scope="treg:catalog"),
        "anonymous": "",
    }
    if auth_kind == "token":
        created = await clients.post(f"/orgs/{account['org_id']}/api-keys", json={"name": "Catalog MCP"},
                                     headers={"X-Treg-Token": account["token"]})
        assert created.is_success, created.text
        tokens["token"] = created.json()["secret"]
    token = tokens[auth_kind]
    expected_group = {"team": account["org"]} if auth_kind in ("identity", "oauth") else None
    settings = get_settings()
    http_calls, statements = [], []
    original_send = httpx.AsyncClient.send

    async def record_send(client, request, **kwargs):
        http_calls.append((request.url.host, request.url.path))
        return await original_send(client, request, **kwargs)

    def record_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async with paired_mcp_session() as client:
        async def inspect():
            if auth_kind == "anonymous":
                return await mcp._catalog_get_impl(DIRECT_ID, None, surface=mcp._TEAM_SURFACE)
            out, _ = await _get(client, token, DIRECT_ID, modern=True)
            return out

        async def measured_lookup():
            callers.clear()
            http_calls.clear()
            statements.clear()
            out = await inspect()
            return out, http_calls.copy(), len(statements)

        engines = {engine.sync_engine for engine in db._engines}
        with monkeypatch.context() as measure:
            measure.setattr(httpx.AsyncClient, "send", record_send)
            for engine in engines:
                event.listen(engine, "before_cursor_execute", record_sql)
            try:
                with monkeypatch.context() as off:
                    off.setattr(settings, "posthog_key", "")
                    with monkeypatch.context() as without_capture:
                        without_capture.setattr(mcp, "_capture_catalog_get", lambda *args, **kwargs: None)
                        baseline = await measured_lookup()
                    assert await measured_lookup() == baseline
                assert await measured_lookup() == baseline
                expected_http = [("treg.internal", f"/catalog/endpoints/{DIRECT_ID}")]
                if auth_kind != "anonymous":
                    expected_http.insert(0, ("localhost", "/mcp/"))
                assert http_calls == expected_http
                if auth_kind == "oauth":
                    assert len(statements) >= 2
            finally:
                for engine in engines:
                    event.remove(engine, "before_cursor_execute", record_sql)
        monkeypatch.setattr(settings, "search_experiment", "shadow")
        monkeypatch.setattr(settings, "typesafe_api_key", "unused-with-no-candidates")
        query = "zzqqxxvvttrr"
        assert not store.candidates(query, store.load(), 1)
        if auth_kind == "anonymous":
            await mcp._catalog_search_impl(query, 1, surface=mcp._TEAM_SURFACE)
        else:
            await _tool(client, "/mcp/", token, "catalog_search", {"query": query}, modern=True)

    (lookup,) = await posthog_events(EVENT)
    (search,) = await posthog_events("catalog_search_judged")
    assert lookup["distinct_id"] == search["distinct_id"] == (search_experiment.caller_key(token) or "anonymous")
    props = lookup["properties"]
    assert props["auth_kind"] == auth_kind
    if expected_group is None:
        assert "$groups" not in props
    else:
        assert props["$groups"] == expected_group
    if auth_kind == "anonymous":
        assert props["mcp_client"] is None and props["mcp_user_agent"] is None


async def test_catalog_get_reuses_personalized_team_header(clients, posthog_events):
    account = (await verified_signup(clients, json={"email": "catalog-personal@example.test"})).json()
    token = session.make_identity(account["id"])
    assert not session.read_identity_claims(token).get("org")
    async with paired_mcp_session() as client:
        out, _ = await _get(client, token, "crawl4ai.watch.list")
    assert out["endpoint"]["your_values"]
    props = await _props(posthog_events)
    assert props["$groups"] == {"team": account["org"]}


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_catalog_get_survives_failed_capture(clients, monkeypatch, path):
    calls = []

    def fail(distinct_id, event_name, properties, *, groups=None):
        calls.append(event_name)
        raise RuntimeError("analytics unavailable")

    token = clients.headers["X-Treg-Token"]
    await _warm_catalog(clients, DIRECT_ID)
    async with paired_mcp_session() as client:
        expected = await _get(client, token, DIRECT_ID, path=path)
        monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite")
        monkeypatch.setattr(analytics, "capture", fail)
        actual = await _get(client, token, DIRECT_ID, path=path)
    assert actual == expected
    assert calls == [EVENT]


@pytest.mark.parametrize("surface,source", [
    (mcp._TEAM_SURFACE, "mcp"),
    (mcp._DIRECTORY_SURFACE, "claude-connector"),
])
@pytest.mark.parametrize("stage", ["internal_auth", "client_get"])
async def test_catalog_get_captures_error_when_lookup_raises(clients, monkeypatch, posthog_events, surface, source, stage):
    account = (await verified_signup(clients, json={"email": f"err-{source}-{stage}@example.test"})).json()
    audience = mcp_oauth.mcp_resource_url("v1" if surface is mcp._TEAM_SURFACE else "v2")
    token = mcp_oauth.make_access_token(
        user_id=account["id"], org_id=account["org_id"], audience=audience, scope="treg:catalog",
    )
    ctx = type("Ctx", (), {"headers": {"authorization": f"Bearer {token}"}})()

    if stage == "internal_auth":
        async def boom(_token):
            raise RuntimeError("primary pool unavailable")

        monkeypatch.setattr(mcp, "_internal_auth", boom)
    else:
        async def boom(_self, *_args, **_kwargs):
            raise RuntimeError("unhandled asgi error")

        monkeypatch.setattr(httpx.AsyncClient, "get", boom)

    with pytest.raises(RuntimeError):
        await mcp._catalog_get_impl(CHILD_ID, ctx, surface=surface)

    props = await _props(posthog_events)
    assert props["source"] == source
    assert props["auth_kind"] == "oauth"
    assert props["outcome"] == "error"
    assert props["status_code"] is None
    assert props["endpoint_id"] == CHILD_ID
    assert props["response_bytes"] is None
    assert type(props["duration_ms"]) is int and props["duration_ms"] >= 0
    if stage == "client_get":
        assert props["$groups"] == {"team": account["org"]}
