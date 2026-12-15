"""Discovery telemetry through both MCP transports and PostHog's batch queue."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import event, select

from conftest import OUTPUT_AA as AA, drain_background_writes, seed_teams, verified_signup
from test_marketplace_call import platform_on  # noqa: F401 - pytest fixture
from test_mcp_catalog_get_analytics import LEGACY_UA, MODERN_NAME, _get, _tool
from test_catalog_find import _abstain
from test_mcp_directory import _generation_endpoint, paired_mcp_session
from test_mcp_search_byok import _add_connected_tool
from test_routing import _relay_by_provider, enrichment_on  # noqa: F401 - pytest fixture

from treg import analytics, mcp, oauth_providers
from treg.api import app
from treg.application import output_experiments
from treg.application.caller_keys import caller_key
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.identity import mcp_oauth, session
from treg.infra import db, judge as judge_infra
from treg.models import HubListing, HubTool, SearchLog
from treg.routers import call as call_routes
from treg.timeutil import utcnow_naive

EVENT = "catalog_search_called"
QUERY = "find work email"
EMPTY_QUERY = "zzqqxxvvttrr"
ROUTED = "treg.people.email.find"
SPOOFED_HEADERS = {
    "x-treg-MCP-caller": "spoofed-caller",
    "X-Treg-Mcp-Client": "spoofed-host",
    "X-treg-mcp-User-Agent": "spoofed-agent",
}


def _response_bytes(out):
    return len(json.dumps(out, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8"))


async def _search(client, token, *, path="/mcp/", modern=True, **arguments):
    out, _ = await _tool(client, path, token, "catalog_search", {"query": QUERY, **arguments}, modern=modern)
    return out


async def _props(posthog_events):
    (captured,) = await posthog_events(EVENT)
    return captured["properties"]


@pytest.fixture
async def account(clients):
    response = await verified_signup(clients, json={"email": "catalog-search@example.test"})
    assert response.is_success, response.text
    return response.json()


def _oauth(account, *, scope="treg:catalog treg:read treg:call"):
    return mcp_oauth.make_access_token(user_id=account["id"], org_id=account["org_id"],
                                      audience=mcp_oauth.mcp_resource_url("v1"), scope=scope)


async def _managed_key(clients, account):
    created = await clients.post(f"/orgs/{account['org_id']}/api-keys", json={"name": "Catalog MCP"},
                                 headers={"X-Treg-Token": account["token"]})
    assert created.is_success, created.text
    return created.json()["secret"]


@pytest.mark.parametrize("path,source", [("/mcp/", "mcp"), ("/mcp/v2/", "claude-connector")])
async def test_catalog_search_records_the_final_page(account, monkeypatch, posthog_events, path, source):
    token = account["token"]
    hunter = oauth_providers.REGISTRY["hunter"]
    await _add_connected_tool(account["org_id"], name="manual-hunter", base_url=hunter.base_url, secret_kind="env")
    monkeypatch.setattr(mcp, "ACCESS_LOOKUP_TIMEOUT_S", 5.0)
    async with paired_mcp_session() as client:
        legacy = await _search(client, token, path=path, modern=False)
        modern = await _search(client, token, path=path)
    assert legacy == modern
    results = modern["results"]
    assert results[0]["endpoint_id"] == ROUTED
    connected = sum(row.get("own_key") is True for row in results)
    assert (connected > 0) is (path == "/mcp/")
    caller = caller_key(token)
    cat = store.load()
    jobs = list(dict.fromkeys(cat.by_id[row["endpoint_id"]]["capability"] for row in results))
    events = await posthog_events(EVENT)
    search_ids = set()
    for captured, host in zip(events, (None, MODERN_NAME[:64]), strict=True):
        assert captured["distinct_id"] == caller
        props = captured["properties"].copy()
        assert "$groups" not in props
        for key in ("$lib", "build", "archive_config"):
            props.pop(key)
        duration = props.pop("duration_ms")
        assert type(duration) is int and duration >= 0
        search_ids.add(props.pop("search_id"))
        assert props == {
            "$process_person_profile": False, "$geoip_disable": True,
            "source": source, "mcp_client": host, "mcp_user_agent": LEGACY_UA[:100], "mcp_caller": caller,
            "team": account["org"], "session": None,
            "shown_endpoint_ids": [row["endpoint_id"] for row in results][:25], "shown_jobs": jobs[:25],
            "judge_ms": None, "judge_error": None, "baseline_empty": None,
            "auth_kind": "identity", "outcome": "ok", "verdict": None, "sort": None,
            "added_within_days": None, "query_empty": False, "shown": len(results),
            "total_matches": modern["total_matches"], "routed_shown": 1, "connected_shown": connected,
            "free_only": False, "daily_free_shown": 0, "daily_free_used_up_shown": 0,
            "daily_free_routed_shown": 0, "daily_free_template_shown": 0, "daily_free_unsupported": path == "/mcp/",
            "access_status": "ok" if path == "/mcp/" else None, "top_endpoint_id": ROUTED,
            "response_bytes": _response_bytes(modern),
        }
    assert len(search_ids) == 2 and all(isinstance(i, str) and len(i) == 16 for i in search_ids)


@pytest.mark.parametrize("outcome,path,arguments", [
    ("empty", "/mcp/", {"query": EMPTY_QUERY}),
    ("invalid_option", "/mcp/", {"sort": "invalid"}),
    ("hidden", "/mcp/v2/", {"limit": 1}),
    ("ok", "/mcp/v2/", {"query": "", "sort": "newest", "added_within_days": 365}),
])
async def test_catalog_search_outcomes(clients, posthog_events, outcome, path, arguments):
    if outcome == "hidden":
        ep = _generation_endpoint()
        arguments = {**arguments, "query": ep["name"] or ep["summary"]}
    async with paired_mcp_session() as client:
        out = await _search(client, clients.headers["X-Treg-Token"], path=path, **arguments)
    props = await _props(posthog_events)
    assert props["outcome"] == outcome
    assert props["response_bytes"] == _response_bytes(out)
    assert props["access_status"] is None and props["connected_shown"] == 0
    assert type(props["shown"]) is int and props["shown"] == len(out.get("results", []))
    if outcome == "ok":
        assert props["shown"] > 0 and props["query_empty"] is True
        assert props["sort"] == "newest" and props["added_within_days"] == 365
    else:
        assert props["shown"] == 0 and props["top_endpoint_id"] is None
        assert props["query_empty"] is False
    if outcome == "hidden":
        assert out["hint"] == mcp._DIRECTORY_HIDDEN_NOTE
    if outcome == "invalid_option":
        assert out["error"] == "invalid_option"
    assert EMPTY_QUERY not in json.dumps(await posthog_events(EVENT))


@pytest.mark.parametrize("handler,source", [
    (mcp.catalog_search, "mcp"), (mcp.directory_catalog_search, "claude-connector"),
])
async def test_catalog_search_captures_error_when_search_raises(account, monkeypatch, posthog_events, handler, source):
    async def fail(*args, **kwargs):
        raise RuntimeError("search failed")

    monkeypatch.setattr(mcp.search_app, "search", fail)
    with pytest.raises(RuntimeError, match="search failed"):
        await handler(QUERY, SimpleNamespace(headers={"authorization": f"Bearer {account['token']}"}))
    props = await _props(posthog_events)
    assert props["source"] == source and props["outcome"] == "error"
    assert props["response_bytes"] is None
    assert props["shown"] == props["routed_shown"] == props["connected_shown"] == 0
    assert props["top_endpoint_id"] is None and props["access_status"] is None


async def test_catalog_search_keeps_limited_hub_ids_out_of_telemetry(account, monkeypatch, posthog_events):
    maker_id = account["org_id"] + 1
    await seed_teams(maker_id)
    maker_slug = f"seeded-team-{maker_id}"
    tool_id = f"{maker_slug}.phosphorescence"
    async with db.session_maker() as sql:
        sql.add(HubTool(org_id=maker_id, tool_id=tool_id, name="phosphorescence", kind="steps",
                        status="live", summary="Measure phosphorescence"))
        sql.add(HubListing(org_id=maker_id, tool_id=tool_id, state="approved", decided_at=utcnow_naive()))
        await sql.commit()
    settings = get_settings()
    monkeypatch.setattr(settings, "hub_enabled", True)
    monkeypatch.setattr(settings, "hub_teams", account["org"])
    token = session.make_identity(account["id"])
    async with paired_mcp_session() as client:
        out = await _search(client, token, query="phosphorescence")
    assert out["results"][0]["endpoint_id"] == tool_id
    props = await _props(posthog_events)
    assert props["top_endpoint_id"] is None and props["access_status"] is None
    assert props["team"] == account["org"]
    assert maker_slug not in json.dumps(await posthog_events(EVENT))


@pytest.mark.parametrize("skipped", ["end_user", "catalog_scope"])
async def test_catalog_search_access_skips_ineligible_sessions(account, posthog_events, skipped):
    async with paired_mcp_session() as client:
        if skipped == "end_user":
            client.headers["X-Treg-End-User"] = "end-user"
        token = _oauth(account, scope="treg:catalog") if skipped == "catalog_scope" else account["token"]
        out = await _search(client, token)
    assert out["results"]
    props = await _props(posthog_events)
    assert props["outcome"] == "ok" and props["access_status"] is None and props["connected_shown"] == 0


@pytest.mark.parametrize("status", ["timeout", "http_error", "error"])
async def test_catalog_search_access_failure_is_reported(account, monkeypatch, posthog_events, status):
    async def access(*_args, **_kwargs):
        if status == "timeout":
            raise TimeoutError
        if status == "error":
            raise RuntimeError("unavailable")
        raise HTTPException(503)

    monkeypatch.setattr(call_routes, "endpoints_access", access)
    token = session.make_identity(account["id"])
    assert not session.read_identity_claims(token).get("org")
    async with paired_mcp_session() as client:
        out = await _search(client, token)
    assert out["results"]
    props = await _props(posthog_events)
    assert props["outcome"] == "ok" and props["response_bytes"] == _response_bytes(out)
    assert props["access_status"] == status
    assert props["connected_shown"] == 0 and props["team"] == account["org"]


@pytest.mark.parametrize("auth_kind", ["identity", "oauth", "token", "anonymous"])
async def test_catalog_search_auth_and_io_budget(clients, account, monkeypatch, posthog_events, auth_kind):
    token = {
        "identity": session.make_identity(account["id"]),
        "oauth": _oauth(account),
        "anonymous": "",
    }.get(auth_kind)
    if auth_kind == "token":
        token = await _managed_key(clients, account)
    monkeypatch.setattr(mcp, "ACCESS_LOOKUP_TIMEOUT_S", 5.0)
    reader = app.state.endpoint_observation_reader
    monkeypatch.setattr(mcp, "_endpoint_observation_reader", reader)
    settings = get_settings()
    http_calls, statements = [], []
    original_send = httpx.AsyncClient.send

    async def record_send(client, request, **kwargs):
        http_calls.append((request.url.host, request.url.path))
        return await original_send(client, request, **kwargs)

    def record_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async with paired_mcp_session() as client:
        async def measured_search():
            http_calls.clear()
            statements.clear()
            if token:
                out = await _search(client, token)
            else:
                out = await mcp.catalog_search(QUERY, SimpleNamespace(headers={}))
            await reader.wait_for_idle()
            await drain_background_writes()
            return out, http_calls.copy(), len(statements)

        with monkeypatch.context() as off:
            off.setattr(settings, "posthog_key", "")
            await measured_search()

        engines = {engine.sync_engine for engine in db._engines}
        with monkeypatch.context() as measure:
            measure.setattr(httpx.AsyncClient, "send", record_send)
            for engine in engines:
                event.listen(engine, "before_cursor_execute", record_sql)
            try:
                with monkeypatch.context() as off:
                    off.setattr(settings, "posthog_key", "")
                    dump = Mock(wraps=json.dumps)
                    classify = Mock(wraps=mcp._auth_kind)
                    off.setattr(mcp, "json", SimpleNamespace(dumps=dump, loads=json.loads))
                    off.setattr(mcp, "_auth_kind", classify)
                    with monkeypatch.context() as without_capture:
                        without_capture.setattr(mcp, "_capture_catalog_search", lambda *args, **kwargs: None)
                        baseline = await measured_search()
                    baseline_dumps = dump.call_count
                    dump.reset_mock()
                    classify.assert_not_called()
                    measured = await measured_search()
                    assert measured == baseline
                    assert dump.call_count == baseline_dumps
                    assert all(call.args[0] is not measured[0] for call in dump.call_args_list)
                    classify.assert_not_called()
                monkeypatch.setattr(settings, "output_experiments", AA)   # dealing the arms reads nothing either
                assert await measured_search() == baseline
                assert bool(http_calls) is bool(token)
                assert all(host != "treg.internal" for host, _ in http_calls)
                if token:
                    assert statements
            finally:
                for engine in engines:
                    event.remove(engine, "before_cursor_execute", record_sql)

    (captured,) = await posthog_events(EVENT)
    assert captured["distinct_id"] == (caller_key(token) or "anonymous")
    assert captured["properties"].get("exp_aa") == output_experiments.arms(token).get("aa")
    assert ("exp_aa" in captured["properties"]) is bool(token)
    props = captured["properties"]
    assert props["auth_kind"] == auth_kind and props["outcome"] == "ok"
    assert props["team"] == (None if auth_kind == "anonymous" else account["org"])
    assert "$groups" not in props
    if auth_kind == "anonymous":
        assert props["mcp_caller"] is None


async def test_catalog_search_carries_the_judge_and_its_searchlog_row(account, monkeypatch, posthog_events):
    settings = get_settings()
    monkeypatch.setattr(settings, "search_experiment", "v2")
    monkeypatch.setattr(settings, "typesafe_api_key", "test-key")
    monkeypatch.setattr(judge_infra, "judge", _abstain)
    assert not store.candidates(EMPTY_QUERY, store.load(), 1)
    token = _oauth(account, scope="treg:catalog")
    async with paired_mcp_session() as client:
        out = await _search(client, token, query=EMPTY_QUERY)
    assert out["results"] == []
    props = await _props(posthog_events)
    assert await posthog_events("catalog_search_judged") == []
    assert props["team"] == account["org"] and props["access_status"] is None
    assert props["baseline_empty"] is True and props["shown_endpoint_ids"] == props["shown_jobs"] == []
    await drain_background_writes()
    async with db.session_maker() as sql:
        (row,) = (await sql.execute(select(SearchLog))).scalars().all()
    assert row.search_id == props["search_id"] and row.engine == "v2" and "arm" not in props
    assert (row.judge_ms, row.judge_error) == (props["judge_ms"], props["judge_error"])
    assert row.source == "mcp" and row.org_id == account["org_id"]


@pytest.mark.parametrize("auth_kind", ["identity", "oauth", "token"])
async def test_mcp_caller_correlates_discovery_routed_child_and_parent_hint(
    clients, account, enrichment_on, monkeypatch, posthog_events, auth_kind,
):
    if auth_kind == "oauth":
        now = time.time()
        tokens = [_oauth(account)]
        with monkeypatch.context() as next_hour:
            next_hour.setattr(mcp_oauth, "time", SimpleNamespace(time=lambda: now + 3600))
            tokens.append(_oauth(account))
        assert tokens[0] != tokens[1]
        key = session.derived_key("mcp-caller")
        caller = hmac.new(key, f"oauth:{account['org_id']}:{account['id']}".encode(), hashlib.sha256).hexdigest()[:16]
        assert caller != hashlib.sha256(f"oauth:{account['org_id']}:{account['id']}".encode()).hexdigest()[:16]
    else:
        tokens = [account["token"] if auth_kind == "identity" else await _managed_key(clients, account)]
        caller = caller_key(tokens[0])
    monkeypatch.setattr(get_settings(), "mark_hint_rate", 1)
    monkeypatch.setattr(get_settings(), "mark_hint_capabilities", ["people.email.find"])
    monkeypatch.setattr(get_settings(), "review_sample_rate", 0)
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "tomba": [(200, {"data": {"email": "person@example.test", "score": 99}})] * len(tokens),
    }, []))

    call_ids = []
    async with paired_mcp_session() as client:
        for token in tokens:
            found = await _search(client, token)
            assert found["results"][0]["endpoint_id"] == ROUTED
            endpoint, _ = await _get(client, token, ROUTED, modern=True)
            assert endpoint["endpoint"]["id"] == ROUTED
            call, _ = await _tool(client, "/mcp/", token, "call", {
                "endpoint_id": ROUTED, "params": {"full_name": "Example Person", "domain": "example.test"},
                "headers": SPOOFED_HEADERS,
            }, modern=True)
            assert call["status"] == 200, call
            call_ids.append(call["call_id"])

    for name in (EVENT, "catalog_get_called", "tool_called", "hint_attached"):
        events = await posthog_events(name)
        assert len(events) == len(tokens)
        for item in events:
            props = item["properties"]
            assert props["mcp_caller"] == caller
            assert props["mcp_client"] == MODERN_NAME[:64] and props["mcp_user_agent"] == LEGACY_UA[:100]
            if name == "hint_attached":
                assert props["endpoint_id"] == ROUTED and props["call_ref"] in call_ids
                assert "call_id" not in props
            else:
                # a per-org key's get names no team unless the tool already resolved it
                team = None if name == "catalog_get_called" and auth_kind == "token" else account["org"]
                assert props["team"] == team and props["session"] is None
            if name == "tool_called":
                assert props["endpoint_id"] != ROUTED
        assert all(token not in json.dumps(events) for token in tokens)


async def test_catalog_search_survives_failed_capture(clients, monkeypatch, posthog_events):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        expected = await _search(client, token)
        capture = Mock(side_effect=RuntimeError("analytics unavailable"))
        monkeypatch.setattr(analytics, "capture", capture)
        assert await _search(client, token) == expected
    capture.assert_called_once()
    assert capture.call_args.args[1] == EVENT
