"""The retired connector path serves the team MCP transport and its OAuth challenge."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.routing import Mount

from conftest import mcp_text_result
from treg import mcp
from treg.domain.identity import mcp_oauth
from treg.bootstrap import create_app
from treg.config import get_settings


MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


@asynccontextmanager
async def paired_mcp_session():
    """Serve the canonical path and its aliases on one fresh transport."""
    fresh = mcp.build_mcp_app()
    host = FastAPI()
    host.add_middleware(mcp.NormalizeMCPPath)
    host.mount("/mcp", fresh)
    async with mcp.mcp_lifespan(fresh):
        async with AsyncClient(transport=ASGITransport(app=host),
                               base_url="http://localhost") as client:
            yield client


async def _rpc(client: AsyncClient, method: str, params=None, token: str | None = None,
               extra_headers: dict | None = None, *, path: str = "/mcp/v2/"):
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    headers.update(extra_headers or {})
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return await client.post(path, json=body, headers=headers)


async def _call_tool(client: AsyncClient, name: str, args: dict, token: str,
                     extra_headers: dict | None = None, *, path: str = "/mcp/v2/") -> dict:
    await _rpc(client, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "alias-test", "version": "1"},
    }, token, extra_headers, path=path)
    response = await _rpc(client, "tools/call", {"name": name, "arguments": args},
                          token, extra_headers, path=path)
    return mcp_text_result(name, response.json())


async def _checked_call_reply(client: AsyncClient, name: str, args: dict, token: str,
                              *, path: str = "/mcp/v2/") -> dict:
    import jsonschema

    listed = await _rpc(client, "tools/list", token=token, path=path)
    schema = next(tool["outputSchema"] for tool in listed.json()["result"]["tools"] if tool["name"] == name)
    response = await _rpc(client, "tools/call", {"name": name, "arguments": args}, token, path=path)
    payload = response.json()
    text = mcp_text_result(name, payload)
    structured = payload["result"]["structuredContent"]
    for reply in (text, structured):
        jsonschema.validate(reply, schema)
        assert list(reply)[-1] == "body"
    return text


async def test_obsolete_connector_setting_boots_one_mcp_mount(monkeypatch):
    monkeypatch.setenv("TREG_CLAUDE_CONNECTOR_ENABLED", "true")
    get_settings.cache_clear()
    try:
        app = create_app("all")
        assert not hasattr(get_settings(), "claude_connector_enabled")
        assert [r.path for r in app.routes if isinstance(r, Mount) and r.path.startswith("/mcp")] == ["/mcp"]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            response = await _rpc(client, "tools/list", path="/mcp/v2")
            assert response.status_code == 401
            assert response.json()["resource_metadata"].endswith("/.well-known/oauth-protected-resource")
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("hub_enabled", [False, True])
async def test_mcp_aliases_preserve_the_wire_contract_and_challenge(monkeypatch, hub_enabled):
    monkeypatch.setattr(get_settings(), "hub_enabled", hub_enabled)
    monkeypatch.delenv("TREG_MCP_ALLOWED_ORIGINS", raising=False)
    token = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url())
    old = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url() + "v2/")
    metadata = get_settings().public_url.rstrip("/") + "/.well-known/oauth-protected-resource"
    async with paired_mcp_session() as client:
        listed = await _rpc(client, "tools/list", token=token, path="/mcp/")
        assert listed.status_code == 200
        names = {tool["name"] for tool in listed.json()["result"]["tools"]}
        assert names == set(mcp._V1_TOOL_SCOPES) - (set() if hub_enabled else mcp._HUB_TOOL_NAMES)
        assert not names.intersection({"catalog_call_read", "catalog_call_write"})
        for path in ("/mcp", "/mcp/", "/mcp/v2", "/mcp/v2/"):
            response = await _rpc(client, "tools/list", token=token, path=path)
            assert response.status_code == 200 and response.content == listed.content
            for bearer, error in ((None, "unauthorized"), (old, "invalid_token")):
                denied = await _rpc(client, "tools/list", token=bearer, path=path)
                assert denied.status_code == 401 and denied.json()["error"] == error
                assert denied.json()["resource_metadata"] == metadata
                challenge = denied.headers["www-authenticate"]
                assert f'resource_metadata="{metadata}"' in challenge and "treg:alias" not in challenge
                if bearer:
                    assert 'error="invalid_token"' in challenge
            blocked = await _rpc(client, "tools/list", token=token, path=path,
                                 extra_headers={"Origin": "https://claude.ai"})
            assert blocked.status_code == 403


async def test_team_unknown_argument_fallback_respects_explicit_method():
    args = {"endpoint_id": "not.a.catalog.endpoint", "payload": {}}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, "opaque-test-token", path="/mcp/")
        own = await _call_tool(client, "call", dict(args, endpoint_id="edge/items", method="head"),
                               "opaque-test-token", path="/mcp/")
    assert "GET" in team["hint"] and "params={...}" in team["hint"] and "body={...}" in team["hint"]
    assert "params={...}" in own["hint"] and "body={...}" not in own["hint"]


@pytest.mark.parametrize("name", ["catalog_call_read", "catalog_call_write"])
async def test_retired_tools_return_migration_errors_without_dispatch(clients, monkeypatch, name):
    def unexpected(*args, **kwargs):
        pytest.fail("retired tool reached the call path")

    monkeypatch.setattr(mcp, "_run_call", unexpected)
    params = {"name": name, "arguments": {"endpoint_id": "tikhub.tiktok.video.comments"}}
    oauth = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url(),
                                        scope="treg:catalog")
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            for token in (clients.headers["X-Treg-Token"], oauth):
                response = await _rpc(client, "tools/call", params, token, path=path)
                assert response.status_code == 200
                result = response.json()["result"]
                assert result["isError"] is True
                message = result["content"][0]["text"]
                assert "catalog_call_read and catalog_call_write on /mcp/v2/ have been retired" in message
                assert "`call` on /mcp/ with the same arguments" in message


async def test_managed_api_key_authenticates_on_both_mcp_paths(clients):
    """A managed key is a normal team bearer; OAuth bridge tokens remain a separate path."""
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    created = (await clients.post(
        f"/orgs/{org_id}/api-keys", json={"name": "MCP client"},
    )).json()
    token = created["secret"]
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            result = await _call_tool(client, "balance", {}, token, path=path)
            assert "balance_micro" in result, (path, result)

    assert (await clients.post(
        f"/orgs/{org_id}/api-keys/{created['id']}/disable",
    )).status_code == 200
    async with paired_mcp_session() as client:
        for path in ("/mcp/", "/mcp/v2/"):
            result = await _call_tool(client, "balance", {}, token, path=path)
            assert "error" in result, (path, result)
            assert "not signed in" in str(result).lower(), (path, result)


async def test_team_and_alias_catalog_search_results_and_prices_match(clients):
    token = clients.headers["X-Treg-Token"]
    args = {"query": "tiktok comments", "limit": 5}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_search", args, token, path="/mcp/")
        alias = await _call_tool(client, "catalog_search", args, token)

    assert team == alias
    assert team["results"] and all("usd_per_call" in row for row in team["results"])
    assert "call(...)" in team["next"]


async def test_job_search_scope_is_visible_in_search_and_location_help(clients):
    token = clients.headers["X-Treg-Token"]
    endpoint = "crawl4ai.indeed.search.jobs"
    async with paired_mcp_session() as client:
        search = await _call_tool(client, "catalog_search", {"query": endpoint}, token)
        row = next(row for row in search["results"] if row["endpoint_id"] == endpoint)
        page = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint}, token)
    assert "US only" in row["name"]
    assert "US only" in page["endpoint"]["input"]["body"]["location"]["note"]


async def test_team_and_alias_endpoint_details_and_balance_match(clients):
    from treg.application import catalog_stats
    from treg.infra.db import session_maker
    assert (await catalog_stats.refresh(session_maker))["caught_up"]
    token = clients.headers["X-Treg-Token"]
    endpoint_args = {"endpoint_id": "tikhub.tiktok.video.comments"}
    async with paired_mcp_session() as client:
        from treg import api as A
        await _call_tool(client, "catalog_get", endpoint_args, token, path="/mcp/")
        await A.app.state.endpoint_observation_reader.wait_for_idle()
        team_endpoint = await _call_tool(
            client, "catalog_get", endpoint_args, token, path="/mcp/",
        )
        alias_endpoint = await _call_tool(client, "catalog_get", endpoint_args, token)
        team_balance = await _call_tool(client, "balance", {}, token, path="/mcp/")
        alias_balance = await _call_tool(client, "balance", {}, token)

    team_hint, *team_other_hints = team_endpoint.pop("hints")
    alias_hint, *alias_other_hints = alias_endpoint.pop("hints")
    assert team_endpoint == alias_endpoint
    assert team_endpoint["endpoint"]["id"] == endpoint_args["endpoint_id"]
    assert "`call`" in team_hint and "catalog_call_" not in team_hint
    assert team_hint == alias_hint
    assert all(label not in hint for hint in (team_hint, alias_hint) for label in ("V1", "V2"))
    assert all("X-Treg-Route-Max-Cost" not in hint for hint in (team_hint, alias_hint))
    assert team_other_hints == alias_other_hints
    assert any(hint.startswith("Top alternative: catalog_get(") for hint in alias_other_hints)
    assert team_balance == alias_balance


async def test_routed_catalog_get_shows_only_measured_latencies_on_both_paths(clients, monkeypatch):
    from treg.api import app

    async def get_many(ids):
        return {key: {"p50_ms": value} for key, value in measured.items() if key in ids}

    measured = {"treg.people.email.find": 75, "tomba.people.email.find": 0, "hunter.people.email.find": None}
    monkeypatch.setattr(app.state.endpoint_observation_reader, "get_many", get_many)
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "treg.people.email.find"}
    async with paired_mcp_session() as client:
        rest = (await clients.get("/catalog/endpoints/" + args["endpoint_id"])).json()
        assert rest["endpoint"]["observed"]["p50_ms"] == 75
        plan = {row["endpoint_id"]: row for row in rest["routing"]["plan"]}
        assert plan["tomba.people.email.find"]["p50_ms"] == 0
        assert "p50_ms" not in plan["hunter.people.email.find"]
        args["limit"] = len(plan)
        team = await _call_tool(client, "catalog_get", args, token, path="/mcp/")
        assert team == await _call_tool(client, "catalog_get", args, token)
        routes = {row["id"]: row for row in team["endpoint"]["routes"]}
        assert routes.keys() == plan.keys()
        assert routes["tomba.people.email.find"]["typical_time"] == "0ms"
        assert "typical_time" not in routes["hunter.people.email.find"]


async def test_a_routed_tool_reads_the_same_on_the_team_mcp_and_the_cli(clients):
    """Every routed id, default and with `limit`: one page, so neither surface can lose a fact the
    other keeps. The call lines, their notes and the next commands are each surface's own."""
    from toon_format import decode
    from treg.domain.catalog import store

    token = clients.headers["X-Treg-Token"]
    own = {"call", "help", "daily_free"}
    async with paired_mcp_session() as client:
        for endpoint_id, ep in store.load().by_id.items():
            if ep.get("kind") != "routed":
                continue
            for limit in (None, 100):
                extra = {"limit": limit} if limit else {}
                out = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint_id, **extra}, token, path="/mcp/")
                page = decode((await clients.get(f"/catalog/endpoints/{endpoint_id}", params=extra,
                                                 headers={"X-Treg-View": "1"})).json()["text"])
                rows = {k: [{a: b for a, b in row.items() if b is not None} for row in page[k]]
                        for k in ("params", "routes", "not_routed") if k in page}
                assert {k: v for k, v in out["endpoint"].items() if k not in own} == {
                    k: v for k, v in (page | rows).items() if k not in own and not k.startswith("call_")}, endpoint_id
                assert json.loads(out["call_template"])["endpoint_id"].startswith(endpoint_id)
                said = [re.findall(r"\d+", h.split("--limit ")[1]) for h in page["help"] if "--limit" in h]
                assert [re.findall(r"\d+", h.split(", limit=")[1]) for h in out["hints"] if ", limit=" in h] == said


async def test_routed_catalog_get_explains_the_ceiling_on_both_paths(clients):
    from treg import api as A

    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "treg.people.email.find"}
    async with paired_mcp_session() as client:
        await _call_tool(client, "catalog_get", args, token)
        await A.app.state.endpoint_observation_reader.wait_for_idle()
        team = await _call_tool(client, "catalog_get", args, token, path="/mcp/")
        alias = await _call_tool(client, "catalog_get", args, token)
    team_hint = team["hints"][0]
    alias_hint = alias["hints"][0]
    assert team == alias
    assert "`call`" in team_hint and "catalog_call_" not in team_hint
    assert "`max_cost_usd`" in team_hint and "X-Treg-Route-Max-Cost" not in team_hint
    assert team_hint == alias_hint
    for hint in (team_hint, alias_hint):
        assert "USD ceiling" in hint
        assert "other routing controls in `headers`" in hint
        assert "V1" not in hint and "V2" not in hint


async def test_catalog_get_shows_a_rows_note(clients):
    from treg.domain.catalog import store
    ep = next(e for e in store.load().endpoints
              if e.get("note"))
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_get", {"endpoint_id": ep["id"]}, token, path="/mcp/")
        alias = await _call_tool(client, "catalog_get", {"endpoint_id": ep["id"]}, token)
    assert team["endpoint"]["note"] == ep["note"]
    assert alias["endpoint"]["note"] == ep["note"]


async def test_team_and_alias_catalog_call_results_match_including_attribution(clients):
    from treg import audit

    await clients.post("/secrets", json={"name": "tikhub", "value": "PAIRED-KEY"})
    token = clients.headers["X-Treg-Token"]
    args = {
        "endpoint_id": "tikhub.tiktok.video.comments",
        "params": {"aweme_id": "7"},
        "headers": {"X-Paired-Test": "same"},
    }
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, token, path="/mcp/")
        alias = await _call_tool(client, "call", args, token)
    await audit.drain()

    assert team["call_id"] != alias["call_id"]
    assert {k: v for k, v in team.items() if k != "call_id"} == {
        k: v for k, v in alias.items() if k != "call_id"
    }
    assert team["status"] == 200
    assert team["body"]["auth"] == "Bearer PAIRED-KEY"
    assert team["body"]["headers"]["x-paired-test"] == "same"
    rows = (await clients.get("/calls")).json()
    assert {row["client"] for row in rows} == {"mcp"}


async def test_catalog_calls_merge_inline_query_on_both_paths(clients):
    await clients.post("/secrets", json={"name": "serpapi", "value": "PAIRED-KEY"})
    token = clients.headers["X-Treg-Token"]
    endpoint = "serpapi.google.serp.organic"
    args = {"endpoint_id": f"{endpoint}?q=coffee+beans", "query": {"engine": "google"}}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, token, path="/mcp/")
        alias = await _call_tool(client, "call", args, token)
    for out in (team, alias):
        assert out["status"] == 200 and out["endpoint_id"] == endpoint
        assert out["body"]["query"]["q"] == "coffee beans"
        assert out["body"]["query"]["engine"] == "google"


async def test_catalog_call_unknown_suggests_ids_and_search_on_both_paths(clients):
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "lusha.company-signals?q=path/value"}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, token, path="/mcp/")
        alias = await _call_tool(client, "call", args, token)
    assert team == alias
    assert team["error"] == "unknown endpoint 'lusha.company-signals'"
    assert team["did_you_mean"][0] == "lusha.companies-signals"
    assert team["hint"] == (f"did you mean {', '.join(team['did_you_mean'])}? Otherwise use catalog_search "
                            "to find the endpoint id.")


async def test_team_and_alias_catalog_call_errors_match(clients):
    token = clients.headers["X-Treg-Token"]
    ambiguous = {
        "endpoint_id": "tikhub.tiktok.video.comments",
        "params": {"aweme_id": "7"},
        "query": {"aweme_id": "7"},
    }
    unknown = {"endpoint_id": "not.a.catalog.endpoint"}
    async with paired_mcp_session() as client:
        team_ambiguous = await _call_tool(client, "call", ambiguous, token, path="/mcp/")
        alias_ambiguous = await _call_tool(client, "call", ambiguous, token)
        team_unknown = await _call_tool(client, "call", unknown, token, path="/mcp/")
        alias_unknown = await _call_tool(client, "call", unknown, token)

    assert team_ambiguous == alias_ambiguous
    assert "params={...}" in team_ambiguous["hint"] and "omit `query`" in team_ambiguous["hint"].lower()
    assert "query string" in team_ambiguous["error"]
    assert team_unknown["error"] == alias_unknown["error"]
    assert team_unknown["did_you_mean"] == alias_unknown["did_you_mean"]
    assert "my_tools" in team_unknown["hint"]
    assert team_unknown == alias_unknown


@pytest.mark.parametrize("endpoint,method,args,slot,reason,correction", [
    ("filtrat.people.email.verify", "POST", {"params": {"email": "invalid-private-email"}},
     "params={...}", "requires body field resolve_catchall", "Required: params.resolve_catchall=false."),
    ("filtrat-finder.companies.enrich", "POST",
     {"params": {"url": "https://www.linkedin.com/company/example", "mode": "invalid-private-mode"}},
     "params={...}", "body.mode must be one of json", "params.mode must be one of json"),
    ("filtrat-finder.companies.enrich", "POST",
     {"body": "not-json"},
     "params={...}", "requires a JSON request body", "`params` requires a JSON request body"),
    ("perplexity.web.search", "POST",
     {"params": {"query": "example", "search_type": "web", "max_results": 99}},
     "params={...}", "body.max_results must be at most 20", "params.max_results must be at most 20"),
    ("dataforseo.google.serp.organic", "POST",
     {"params": [{"keyword": "coffee", "location_code": "invalid-private-loc", "language_code": "en"}]},
     "params=[...]", "body.0.location_code must be a whole number", "params.0.location_code must be a whole number"),
    ("apify.linkedin.search.jobs", "POST",
     {"query": {"timeout": 90}, "body": "not-json"},
     "query={...}` and the request body in `body={...}", "requires a JSON request body", "`body` requires a JSON request body"),
    ("brightdata.instagram.user.profile", "POST",
     {"query": {"dataset_id": "gd_l1vikfch901nx3by4"}, "body": {"input": "invalid-private-list"}},
     "query={...}` and the request body in `body=[...]", "body.input must be an array", "body.input must be an array"),
    ("perplexity.web.research.status", "GET", {}, "params={...}", "needs --query id=<value>", "Required: params.id"),
    ("perplexity.web.research.cancel", "POST", {}, "query={...}", "needs --query id=<value>", "Required: query.id"),
    ("hunter.companies.emails", "GET", {"params": {"domain": "example.com", "limit": "invalid-private-count"}},
     "params={...}", "queryParams.limit must be a whole number", "params.limit must be a whole number"),
])
async def test_catalog_call_parameter_recovery_on_both_paths(
    clients, monkeypatch, endpoint, method, args, slot, reason, correction,
):
    from treg.application.call import service

    async def no_relay(*args, **kwargs):
        pytest.fail("a refused call reached the provider")

    monkeypatch.setattr(service, "relay", no_relay)
    monkeypatch.setattr(get_settings(), "param_check", "refuse")
    token = clients.headers["X-Treg-Token"]
    request = {"endpoint_id": endpoint, **args}
    raw_kwargs: dict = {}
    if "query" in args:
        raw_kwargs["params"] = args["query"]
    if "body" in args:
        if isinstance(args["body"], str):
            raw_kwargs["content"] = args["body"].encode()
        else:
            raw_kwargs["json"] = args["body"]
    elif "params" in args:
        raw_kwargs["json" if method == "POST" else "params"] = args["params"]
    raw = await clients.request(method, f"/call/{endpoint}", **raw_kwargs)
    async with paired_mcp_session() as client:
        team = await _checked_call_reply(client, "call", request, token, path="/mcp/")
        alias = await _checked_call_reply(client, "call", request, token)
        catalog = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint}, token)

    assert raw.status_code == 400 and raw.headers["X-Treg-Error"]
    assert reason in raw.text and "invalid-private-" not in raw.text
    for result in (team, alias):
        assert result["status"] == 400 and result["whose_error"] == "treg"
        assert result["body"] == raw.json()
        assert slot in result["hint"] and "--query" not in result["hint"]
        assert "--method" not in result["hint"] and "invalid-private-" not in result["hint"]
    assert team["hint"].startswith(correction)
    assert alias["hint"] == team["hint"]
    assert "call_template" in team["hint"] and team["call_template"] == catalog["call_template"]
    assert alias["call_template"] == team["call_template"]


async def test_catalog_call_header_refusal_does_not_blame_body_slot(clients, monkeypatch):
    from treg.application.call import service

    async def no_relay(*args, **kwargs):
        pytest.fail("a refused call reached the provider")

    monkeypatch.setattr(service, "relay", no_relay)
    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "test-platform-key")
    monkeypatch.setenv("TREG_PLATFORM_KEY_ANYMAILFINDER", "test-platform-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "fishaudio,anymailfinder")
    get_settings.cache_clear()
    fish = {"endpoint_id": "fishaudio.tts.s2-1-pro", "params": {"text": "hello", "format": "mp3"}}
    amf = {"endpoint_id": "anymailfinder.people.email.find",
           "params": {"domain": "example.com", "full_name": "Jane Doe"},
           "headers": {"X-Webhook-Url": "https://example.com/hook"}}
    token = clients.headers["X-Treg-Token"]
    try:
        async with paired_mcp_session() as client:
            fish_team = await _call_tool(client, "call", fish, token, path="/mcp/")
            amf_team = await _call_tool(client, "call", amf, token, path="/mcp/")
            amf_dir = await _call_tool(client, "call", amf, token)
    finally:
        get_settings.cache_clear()

    assert fish_team["status"] == 400 and fish_team["whose_error"] == "treg"
    assert fish_team["body"]["detail"]["parameter"] == "headers.model"
    assert "headers.model" in fish_team["hint"] and "s2.1-pro" in fish_team["hint"].split("catalog_get")[0]
    assert "headers={...}" in fish_team["hint"] and "params={...}" not in fish_team["hint"]
    assert "call_template" not in fish_team and "catalog_get(endpoint_id='fishaudio.tts.s2-1-pro')" in fish_team["hint"]
    for result in (amf_team, amf_dir):
        assert result["status"] == 400 and result["whose_error"] == "treg"
        assert result["body"]["detail"]["parameter"] == "headers.x-webhook-url"
        assert "headers={...}" in result["hint"] and "params={...}" not in result["hint"]
        assert "example.com/hook" not in json.dumps(result)
        assert "call_template" not in result
    assert "headers.x-webhook-url" in amf_team["hint"] and "does not take" in amf_team["hint"]


async def test_catalog_call_body_refusal_omits_template_when_required_headers_missing(clients, monkeypatch):
    from treg.application.call import service
    from treg.domain.catalog import store

    async def no_relay(*args, **kwargs):
        pytest.fail("a refused call reached the provider")

    monkeypatch.setattr(service, "relay", no_relay)
    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "test-platform-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "fishaudio")
    monkeypatch.setenv("TREG_PARAM_CHECK", "refuse")
    get_settings.cache_clear()
    request = {
        "endpoint_id": "fishaudio.tts.s2-1-pro",
        "headers": {"model": "s2.1-pro"},
        "params": {"text": "hello", "temperature": 9},
    }
    token = clients.headers["X-Treg-Token"]
    try:
        async with paired_mcp_session() as client:
            team = await _call_tool(client, "call", request, token, path="/mcp/")
    finally:
        get_settings.cache_clear()

    assert team["status"] == 400 and team["whose_error"] == "treg"
    assert team["body"]["detail"]["parameter"] == "body.temperature"
    assert "params.temperature must be at most 1" in team["hint"]
    assert "params={...}" in team["hint"]
    assert "call_template" not in team and "catalog_get(endpoint_id='fishaudio.tts.s2-1-pro')" in team["hint"]
    # Optional headers alone must not block recovery templates, whereas platform_request header rules must.
    opt_hdr_ep = store.load().by_id["leadsforge.people.email.find.bulk"]
    assert mcp._recovery_call_template(opt_hdr_ep, "body") is not None
    assert mcp._recovery_call_template({**opt_hdr_ep, "platform_request": {"headers.X-Mode": "strict"}}, "body") is None


@pytest.mark.parametrize("endpoint,wrong_method,expected_method,params", [
    ("tikhub.tiktok.video.comments", "POST", "GET", {"aweme_id": "7"}),
    ("crawl4ai.watch.delete", "GET", "DELETE", {"monitor_id": "mon_user_real_id"}),
])
async def test_team_method_refusal_keeps_caller_arguments_without_template(
    clients, endpoint, wrong_method, expected_method, params,
):
    token = clients.headers["X-Treg-Token"]
    raw = await clients.request(wrong_method, f"/call/{endpoint}", params=params)
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", {
            "endpoint_id": endpoint, "method": wrong_method, "query": params,
        }, token, path="/mcp/")

    assert team["status"] == raw.status_code == 400 and "--method" in raw.text
    assert team["body"] == raw.json()
    assert "--method" not in team["hint"]
    assert "call_template" not in team
    assert f"Use method={expected_method!r} and keep your original arguments." in team["hint"]


async def test_team_parameter_recovery_omits_incomplete_and_team_scoped_templates(clients, monkeypatch):
    from treg.application.call import service

    async def no_relay(*args, **kwargs):
        pytest.fail("a refused call reached the provider")

    monkeypatch.setattr(service, "relay", no_relay)
    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "test-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai")
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "param_check", "refuse")
    token = clients.headers["X-Treg-Token"]
    try:
        async with paired_mcp_session() as client:
            # Team-scoped endpoint needing caller_email/team_label must fall back to catalog_get.
            watch = await _call_tool(client, "call", {"endpoint_id": "crawl4ai.watch.create", "params": {}},
                                     token, path="/mcp/")
            # Endpoint with an undeclared URL path segment whose template lacks {country} must fall back to catalog_get.
            loc = await _call_tool(client, "call", {"endpoint_id": "dataforseo.serp-bing-locations-country"},
                                   token, path="/mcp/")
            # Strict-query GET endpoint called with a body must direct parameters to params={...}, not body={...}.
            strict_get = await _call_tool(client, "call", {
                "endpoint_id": "fishaudio.voices.discover",
                "params": {"self": "false", "licensed": "true"},
                "body": {"extra": 1},
            }, token, path="/mcp/")
    finally:
        get_settings.cache_clear()

    assert watch["status"] == 400 and "call_template" not in watch
    assert "params.agent" in watch["hint"] and watch["body"]["detail"]["expected"] in watch["hint"]
    assert "catalog_get(endpoint_id='crawl4ai.watch.create')" in watch["hint"]
    assert loc["status"] == 400 and "call_template" not in loc
    assert "params.country" in loc["hint"] and "--query" not in loc["hint"]
    assert "params={...}" in loc["hint"]
    assert "catalog_get(endpoint_id='dataforseo.serp-bing-locations-country')" in loc["hint"]
    assert strict_get["status"] == 400
    assert strict_get["body"]["detail"]["constraint"] == {"parameter": "body", "rule": "undeclared"}
    assert "takes query parameters in `params={...}`, not a request body" in strict_get["hint"]
    assert "Send the request body" not in strict_get["hint"]


async def test_catalog_call_does_not_add_recovery_to_a_vendor_400(clients, monkeypatch):
    from treg.application.call import service
    from test_marketplace_call import _fake_relay

    body = {"detail": {"error": "catalog_parameter_invalid", "parameter": "queryParams.aweme_id"}}
    monkeypatch.setattr(service, "relay", _fake_relay(400, json.dumps(body).encode()))
    await clients.post("/secrets", json={"name": "tikhub", "value": "test-key"})
    request = {"endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", request, token, path="/mcp/")
        alias = await _call_tool(client, "call", request, token)

    for result in (team, alias):
        assert result["status"] == 400 and result["whose_error"] == "provider"
        assert result["body"] == body
        assert "call_template" not in result and "hint" not in result


async def test_catalog_call_cost_ceiling_refusal_names_the_available_controls(clients, monkeypatch):
    from treg.application.call import service

    async def no_relay(*args, **kwargs):
        pytest.fail("a call over its ceiling reached the provider")

    monkeypatch.setattr(service, "relay", no_relay)
    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "test-platform-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    request = {"endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"},
               "headers": {"X-Treg-Route-Max-Cost": "0.000001"}}
    token = clients.headers["X-Treg-Token"]
    try:
        async with paired_mcp_session() as client:
            team = await _call_tool(client, "call", request, token, path="/mcp/")
            alias = await _call_tool(client, "call", request, token)
            invalid = await _call_tool(client, "call", {
                **request, "headers": {"X-Treg-Route-Max-Cost": "private-input"},
            }, token, path="/mcp/")
    finally:
        get_settings.cache_clear()

    assert invalid["status"] == 400 and "private-input" not in json.dumps(invalid)
    assert "headers.x-treg-route-max-cost must be a USD number" in invalid["hint"]
    for result in (team, alias):
        assert result["status"] == 402 and result["whose_error"] == "treg"
        assert result["body"]["detail"]["error"] == "route_max_cost"
        assert "count" in result["hint"] and "balance" not in result["hint"]
        assert "call_template" not in result
    assert team["body"] == alias["body"]
    assert "`max_cost_usd`" in team["hint"] and "X-Treg-Route-Max-Cost" not in team["hint"]
    assert team["hint"] == alias["hint"]


@pytest.mark.parametrize("endpoint,near", [
    ("treg.email.find", "treg.people.email.find"),
    ("lusha.company-signals", None),
    ("example.missing-tool", None),
])
async def test_catalog_get_unknown_uses_mcp_recovery(clients, monkeypatch, endpoint, near):
    monkeypatch.setattr(get_settings(), "paused_providers", "lusha")
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint}, token, path="/mcp/")
        alias = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint}, token)

    assert team == alias and "unknown endpoint" in team["error"]
    assert "treg catalog search" not in json.dumps(team)
    if near:
        assert team["did_you_mean"][0] == near and team["hints"][0].startswith(f"did you mean {near}")
        assert team["hints"][0].endswith(
            '? Otherwise use catalog_search(query="<what you want to do>") to find the endpoint id.')
    else:
        assert team["did_you_mean"] == [] and "catalog_search(query=" in team["hints"][0]


@pytest.mark.parametrize("routed", [True, False])
async def test_catalog_get_paused_names_an_active_alternative(clients, monkeypatch, routed):
    from treg import oauth_providers
    from treg.domain.catalog import store

    endpoint = "exa.web.search"
    monkeypatch.setattr(get_settings(), "paused_providers", "exa,perplexity")
    monkeypatch.setattr(get_settings(), "routed_discovery", "on" if routed else "off")
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint}, token, path="/mcp/")
        alias = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint}, token)

    assert team == alias and team["error"] == "provider_paused"
    (hint,) = team["hints"]
    alternative = hint.split("'", 2)[1]
    assert f"catalog_get(endpoint_id={alternative!r})" in hint
    row = store.load().by_id[alternative]
    assert row["capability"] == "web.search" and not row.get("status")
    assert not oauth_providers.is_paused(row["provider"])
    assert (alternative == "treg.web.search") is routed


async def test_catalog_get_paused_ranks_platform_eligible_core_sibling_first(clients, monkeypatch):
    from treg.domain.catalog import store

    cat = store.load()
    rows = cat.for_capability("google.domain.competitors")
    assert not cat.platform_eligible(rows[0])
    assert any(cat.platform_eligible(r) for r in rows[1:])
    monkeypatch.setattr(get_settings(), "paused_providers", "semrush")
    monkeypatch.setattr(get_settings(), "routed_discovery", "off")
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_get", {"endpoint_id": "semrush.google.domain.competitors"},
                                token, path="/mcp/")
    assert team["error"] == "provider_paused"
    alternative = team["hints"][0].split("'", 2)[1]
    chosen = cat.by_id[alternative]
    assert cat.platform_eligible(chosen) and chosen["tier"] == "core"


async def test_both_mcp_paths_preserve_oauth_remediation_fields(clients):
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "instagram.hashtag-search"}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, token, path="/mcp/")
        alias = await _call_tool(client, "call", args, token)

    assert team["status"] == alias["status"] == 428
    assert team["body"] == alias["body"]
    detail = team["body"]["detail"]
    assert detail["error"] == "authorization_missing"
    assert detail["provider"] == "instagram"
    assert detail["required_authorization_method"] == "facebook-page"
    assert detail["required_capability"] == "page-tools"
    assert detail["cli_command"].endswith("--capability page-tools")



async def test_alias_catalog_call_uses_shared_credentials_headers_errors_and_audit(clients):
    from treg import audit

    await clients.post("/secrets", json={"name": "tikhub", "value": "DIRECTORY-KEY"})
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        result = await _call_tool(client, "call", {
            "endpoint_id": "tikhub.tiktok.video.comments",
            "params": {"aweme_id": "7"},
            "headers": {"X-Test-Header": "kept", "X-Treg-Token": "blocked"},
        }, token, {"X-Treg-Meta": "customer=alias_test"})
    await audit.drain()

    assert result["status"] == 200
    assert result["body"]["auth"] == "Bearer DIRECTORY-KEY"
    assert result["body"]["headers"]["x-test-header"] == "kept"
    assert result["body"]["headers"].get("x-treg-token") != "blocked"
    assert "cost_usd" not in result or result["cost_usd"] is None
    row = (await clients.get("/calls")).json()[0]
    assert row["client"] == "mcp"
    assert row["tags"] == {"customer": "alias_test"}


async def test_alias_metering_and_idempotency_use_the_shared_money_path(clients, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "DIRECTORY-PLATFORM-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    try:
        org_id = (await clients.get("/orgs")).json()[0]["org_id"]

        async def current_balance() -> int:
            body = (await clients.get(f"/orgs/{org_id}/balance")).json()
            return body["balance_micro"]

        token = clients.headers["X-Treg-Token"]
        args = {
            "endpoint_id": "tikhub.tiktok.video.comments",
            "params": {"aweme_id": "7"},
            "idempotency_key": "alias-one-call",
        }
        before = await current_balance()
        async with paired_mcp_session() as client:
            first = await _call_tool(client, "call", args, token)
            second = await _call_tool(client, "call", args, token)
        after = await current_balance()

        assert first["status"] == 200 and first["cost_usd"] > 0
        assert second["status"] == 200 and second["replayed"] is True
        assert second["body"] == first["body"]
        assert before - after == round(first["cost_usd"] * 1_000_000)
    finally:
        get_settings.cache_clear()


async def test_alias_write_call_and_insufficient_balance_errors_use_shared_behavior(
    clients, monkeypatch,
):
    from sqlmodel import select

    from treg.infra.db import session_maker
    from treg.models import Org

    await clients.post("/secrets", json={"name": "dataforseo", "value": "user:password"})
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        write = await _call_tool(client, "call", {
            "endpoint_id": "dataforseo.web.page.audit",
            "body": [{"url": "https://example.com"}],
        }, token)
    assert write["status"] == 200
    assert json.loads(write["body"]["body"]) == [{"url": "https://example.com"}]

    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "DIRECTORY-PLATFORM-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    try:
        org_id = (await clients.get("/orgs")).json()[0]["org_id"]
        async with session_maker() as db:
            org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
            org.balance_micro = 0
            db.add(org)
            await db.commit()
        args = {"endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}
        async with paired_mcp_session() as client:
            refused = await _call_tool(client, "call", args, token)
            team = await _call_tool(client, "call", args, token, path="/mcp/")
        assert team["status"] == refused["status"] == 402
        assert team["hint"] == refused["hint"]
        for answer in (refused, team):
            # The one link is the caller's own referral link.
            blob = json.dumps({k: v for k, v in answer.items() if k not in ("referral", "user_notice")})
            assert "topup_url" not in blob and "http://" not in blob and "https://" not in blob
            assert "/?ref=" in answer["referral"]["link"]
        assert "retry_after" not in team
        assert team["hint"].startswith("Do not retry paid catalog calls")
        assert "another paid catalog provider will also fail" in team["hint"]
        assert "Team → Billing" in team["hint"]
        assert '"action": "topup"' in json.dumps(team)
        async with session_maker() as db:
            org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
            org.stripe_customer_id, org.stripe_default_pm = "cus_1", "pm_1"
            db.add(org)
            await db.commit()
        async with paired_mcp_session() as client:
            team = await _call_tool(client, "call", args, token, path="/mcp/")
        said = json.dumps({k: v for k, v in team.items() if k not in ("referral", "user_notice")})
        assert '"action": "enable_autotopup"' in said and "this team has a saved card" in said
        assert "topup_url" not in said and "https://" not in said
    finally:
        get_settings.cache_clear()


async def test_own_key_credit_hold_stops_retries_on_both_paths(clients, monkeypatch, no_own_key_fallback):
    import time

    from treg.infra import own_key_credit

    now = time.time()

    async def held(key):
        assert key is not None
        return own_key_credit.Held(3, 402, get_settings().public_url, now, now + 60)

    monkeypatch.setattr(get_settings(), "own_key_credit_hold_s", 60)
    monkeypatch.setattr(own_key_credit, "read", held)
    await clients.post("/secrets", json={"name": "tikhub", "value": "test-key"})
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}
    async with paired_mcp_session() as client:
        alias = await _checked_call_reply(client, "call", args, token)
        team = await _checked_call_reply(client, "call", args, token, path="/mcp/")
    for reply in (alias, team):
        assert reply["status"] == 402 and reply["whose_error"] == "treg"
        assert reply["body"]["detail"]["error"] == "own_key_out_of_credit"
        assert reply["retry_after"]
        assert "topup_url" not in json.dumps(reply) and "#billing" not in json.dumps(reply)
        # Only treg's own pages that sell nothing.
        own_host = urlsplit(get_settings().public_url).hostname
        assert all(urlsplit(u).hostname == own_host for u in re.findall(r"https?://[^\s\"]+", json.dumps(reply)))
    assert alias["hint"] == team["hint"]
    assert team["hint"].startswith("Do not retry with this team key.")
    assert "Ask a team admin to top up that provider account" in team["hint"]
    assert "Team → Billing" not in team["hint"]


async def test_dead_key_names_the_live_mcp_connection(clients):
    args = {"endpoint_id": "anymailfinder.account"}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, "dead-token", path="/mcp/")
        alias = await _call_tool(client, "call", args, "dead-token")
        balance = await _call_tool(client, "balance", {}, "dead-token")
    assert balance == alias == team
    assert team["hint"].startswith("Do not retry treg MCP tools in this session")
    assert team["hint"].endswith(mcp._dead_mcp_key_problem()["hint"])
    assert team["error"] == mcp._DEAD_KEY_ERROR


@pytest.mark.parametrize(("args", "auth_kind"), [
    ({"endpoint_id": "google-ads.accounts"}, "oauth"),
    ({"endpoint_id": "anymailfinder.account"}, "key"),
    ({"endpoint_id": "tikhub.tiktok.video.comments", "params": {"aweme_id": "7"}}, "key"),
    ({"endpoint_id": "ashby.companies.jobs", "params": {"board": "example"}}, "public"),
])
async def test_credential_missing_keeps_commands_only_on_http(clients, monkeypatch, args, auth_kind):
    monkeypatch.setattr(get_settings(), "platform_providers", "greenhouse")
    token = clients.headers["X-Treg-Token"]
    endpoint = args["endpoint_id"]
    http = await clients.get(f"/call/{endpoint}", params=args.get("params"))
    assert http.status_code == 404 and http.headers["X-Treg-Error-Code"] == "credential_missing"
    detail = http.json()["detail"]
    assert "treg tool add" in detail
    assert ("treg connections connect" in detail) == (auth_kind != "public")
    assert ("treg secret add" in detail) == (auth_kind == "key")
    async with paired_mcp_session() as client:
        alias = await _checked_call_reply(client, "call", args, token)
        team = await _checked_call_reply(client, "call", args, token, path="/mcp/")
    assert alias["body"] == team["body"]
    for reply in (alias, team):
        assert reply["status"] == 404 and reply["whose_error"] == "treg"
        assert reply["body"]["detail"].startswith(detail.splitlines()[0])
        for command in ("treg connections connect", "treg secret add", "treg tool add"):
            assert command not in json.dumps(reply)
        assert "platform_key_missing" not in json.dumps(reply)
    assert alias["hint"] == team["hint"]
    assert team["hint"].startswith(f"Do not retry {endpoint}.")
    if auth_kind == "public":
        assert "keyless API is not enabled" in team["hint"]
        assert "catalog_get(endpoint_id='treg.companies.jobs')" in team["hint"]
        assert "connect" not in team["hint"]


@pytest.mark.parametrize(('path', 'tool'), [('/mcp/', 'call')])
@pytest.mark.parametrize('sampled', [False, True])
async def test_feedback_hint_only_wraps_successful_sampled_calls(clients, monkeypatch, path, tool, sampled):
    from treg import analytics, hints
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'SYNTHETIC-PLATFORM-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    monkeypatch.setattr(hints, 'sampled', lambda kind, _: sampled if kind == 'feedback' else False)
    events = []
    monkeypatch.setattr(analytics, 'capture', lambda *args, **kw: events.append((args, kw)))
    body = b'{"data":{"items":[]}}'
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, body))
    token = clients.headers['X-Treg-Token']
    args = {'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'},
            'idempotency_key': 'feedback-hint-test'}
    try:
        async with paired_mcp_session() as client:
            first = await _call_tool(client, tool, args, token, path=path)
            replay = await _call_tool(client, tool, args, token, path=path)
            monkeypatch.setattr(call_service, 'relay', _fake_relay(503, b'{"error":"unavailable"}'))
            failed = await _call_tool(client, tool, {**args, 'idempotency_key': 'failed'}, token, path=path)
        assert first.get('status') == 200, first
        assert first['body'] == json.loads(body)
        assert first.get('hint') == (hints.HINT if sampled else None)
        assert first['call_id']
        assert replay['replayed'] is True
        assert 'stored answer' in replay['hint']
        assert replay['call_id'] == first['call_id']
        assert failed['status'] == 503
        assert failed.get('hint') != hints.HINT
        exposures = [a for a, _ in events if a[1] == 'hint_attached']
        assert len(exposures) == int(sampled)
        if sampled:
            assert exposures[0][2]['call_ref'] == first['call_id']
            assert 'body' not in exposures[0][2]
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(('path', 'tool'), [('/mcp/', 'call')])
async def test_review_hint_wins_over_feedback_and_replay_wins_over_review(clients, monkeypatch, path, tool):
    from treg import hints
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'SYNTHETIC-PLATFORM-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    monkeypatch.setattr(hints, 'sampled', lambda kind, ref: True)
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"data":{"items":[]}}'))
    args = {'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'},
            'idempotency_key': 'review-hint-test'}
    try:
        async with paired_mcp_session() as client:
            first = await _call_tool(client, tool, args, clients.headers['X-Treg-Token'], path=path)
            replay = await _call_tool(client, tool, args, clients.headers['X-Treg-Token'], path=path)
        assert first['hint'] == hints.review_hint(first['call_id'])
        assert replay['replayed'] is True
        assert 'stored answer' in replay['hint']
    finally:
        get_settings.cache_clear()


async def test_team_mcp_renders_the_mark_hint_text(clients, monkeypatch):
    from treg import hints
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'SYNTHETIC-PLATFORM-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    monkeypatch.setattr(hints, 'sampled', lambda kind, ref: kind == 'mark')
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"data":{"items":[]}}'))
    args = {'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'}}
    try:
        async with paired_mcp_session() as client:
            team = await _call_tool(client, 'call', {**args, 'idempotency_key': 'mark-team'},
                                    clients.headers['X-Treg-Token'], path='/mcp/')
        assert team['hint'] == hints.mark_hint(team['call_id'])[1]
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_capacity_refusal_carries_no_sampled_hint(clients, monkeypatch, path):
    from treg import hints
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'SYNTHETIC-PLATFORM-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    monkeypatch.setattr(hints, 'sampled', lambda kind, ref: True)
    monkeypatch.setattr(call_service, 'relay', _fake_relay(402, b'{"error":"payment required"}'))
    try:
        async with paired_mcp_session() as client:
            result = await _call_tool(client, "call", {
                'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'},
            }, clients.headers['X-Treg-Token'], path=path)
        # treg's own account answered 402: treg's refusal, never the team's balance hint.
        assert result['status'] == 503 and result['whose_error'] == 'treg'
        assert result['body']['detail']['error'] == 'provider_capacity_unavailable'
        assert 'payment required' not in json.dumps(result) and 'hint' not in result
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_review_pending_hint_reaches_both_paths(clients, monkeypatch, path):
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    note = "This may be because Meta has not yet approved a_scope for treg's app."

    def _note(response, secrets, body, charged, endpoint_id):
        call_service._set_response_header(response, 'X-Treg-Review-Pending', 'a_scope')
        call_service._set_response_header(response, 'X-Treg-Review-Pending-Text', note)

    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'SYNTHETIC-PLATFORM-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    monkeypatch.setattr(call_service, 'relay', _fake_relay(403, b'{"error":{"code":10}}'))
    monkeypatch.setattr(call_service, '_note_review_refusal', _note)
    try:
        async with paired_mcp_session() as client:
            result = await _call_tool(client, "call", {
                'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'},
            }, clients.headers['X-Treg-Token'], path=path)
        assert result['status'] == 403
        assert result['hint'] == note
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(("kind", "status", "body", "endpoint", "route", "guidance"), [
    ("miss", 400, b'{"error":true,"error_code":"NO_MATCH"}',
     "prospeo.people.email.find", "treg.people.email.find", "try other providers automatically"),
    ("paid_miss", 200, b'{"results":[],"usage":{"credits":1}}',
     "tavily.web.search", "treg.web.search", "try other providers automatically"),
    ("rate_limit", 429, b'{"error":"too many requests"}',
     "tomba.people.email.find", "treg.people.email.find", "rate-limited"),
    ("outage", 503, b'{"error":"service unavailable"}',
     "tomba.people.email.find", "treg.people.email.find", "automatic fallback"),
    ("success", 200, b'{"data":{"email":"person@example.com"}}',
     "tomba.people.email.find", "treg.people.email.find", "Prefer it next time"),
])
async def test_call_result_guidance_matches_on_both_paths(
    clients, monkeypatch, kind, status, body, endpoint, route, guidance,
):
    from treg.application.call import service
    from treg.domain.catalog import store
    from tests.test_marketplace_call import _fake_relay

    provider = endpoint.split(".", 1)[0]
    with monkeypatch.context() as env:
        env.setenv(f"TREG_PLATFORM_KEY_{provider.upper()}", "TEST-PROVIDER-KEY")
        env.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "TEST-TOMBA-SECRET")
        env.setenv("TREG_PLATFORM_PROVIDERS", provider)
        get_settings.cache_clear()
        env.setattr(service, "relay", _fake_relay(status, body))
        ep = store.load().by_id[endpoint]
        params = {
            "prospeo.people.email.find": {
                "enrich_mobile": False, "only_verified_email": True, "only_verified_mobile": False,
                "data": {"linkedin_url": "https://www.linkedin.com/in/example-person"},
            },
            "tavily.web.search": {"query": "example query", "include_usage": True},
            "tomba.people.email.find": {"full_name": "Example Person", "domain": "example.com"},
        }[endpoint]
        args = {"endpoint_id": endpoint, "params": params}
        token = clients.headers["X-Treg-Token"]
        try:
            async with paired_mcp_session() as client:
                team = await _checked_call_reply(client, "call", args, token, path="/mcp/")
                alias = await _checked_call_reply(client, "call", args, token)
        finally:
            get_settings.cache_clear()

    for result in (team, alias):
        assert result["status"] == status, result
        assert result["routed_tool"] == route and guidance in result["suggestion"]
        if kind != "success" and "call_template" not in result:
            assert f"catalog_get(endpoint_id={route!r})" in result["suggestion"]
        if status >= 400:
            assert result["whose_error"] == "provider"
        if kind.endswith("miss"):
            assert "If the user allows other providers" in result["suggestion"]
            assert "no match" in result["hint"] and "cost_usd shows what was billed" in result["hint"]
        if kind == "miss":
            assert ep["miss"]["means"] in result["hint"] and result["cost_usd"] == 0
        if kind == "paid_miss":
            assert result["cost_usd"] > 0 and "free" not in result["hint"]
    if kind.endswith("miss"):
        assert team["result_state"] == "empty"
    else:
        assert "result_state" not in team


async def test_paid_2xx_miss_composes_invitation(
    clients, monkeypatch,
):
    from treg import analytics, hints
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    with monkeypatch.context() as env:
        env.setenv("TREG_PLATFORM_KEY_TAVILY", "TEST-TAVILY-KEY")
        env.setenv("TREG_PLATFORM_PROVIDERS", "tavily")
        get_settings.cache_clear()
        events = []
        env.setattr(analytics, "capture", lambda *args, **kw: events.append((args, kw)))
        env.setattr(call_service, "relay", _fake_relay(200, b'{"results":[],"usage":{"credits":1}}'))
        env.setattr(hints, "sampled", lambda candidate, _ref: candidate == "review")

        base_args = {"endpoint_id": "tavily.web.search", "params": {"query": "example query", "include_usage": True}}
        token = clients.headers["X-Treg-Token"]
        try:
            async with paired_mcp_session() as client:
                team = await _call_tool(client, "call", {**base_args, "idempotency_key": "team-review"},
                                        token, path="/mcp/")
        finally:
            get_settings.cache_clear()

    empty_prefix = "The provider returned no match. cost_usd shows what was billed."
    assert team["status"] == 200 and team["result_state"] == "empty"
    assert team["cost_usd"] > 0
    assert "try other providers automatically" in team["suggestion"]
    assert team.get("compare") is None
    assert team["hint"] == f"{empty_prefix} {hints.review_hint(team['call_id'])}"

    attached = [a[2] for a, _ in events if a[1] == "hint_attached"]
    assert len(attached) == 1
    assert attached[0]["kind"] == "review" and attached[0]["call_ref"] == team["call_id"]
