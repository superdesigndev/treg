"""The Claude directory MCP is catalog-only and OAuth-isolated from the team MCP."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.routing import Mount

from conftest import mcp_text_result
from treg import mcp
from treg.domain.identity import mcp_oauth
from treg.routers import auth as auth_routes
from treg.bootstrap import create_app
from treg.config import get_settings


MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


@asynccontextmanager
async def directory_session():
    fresh = mcp.build_mcp_app(server=mcp.directory_mcp, resource_version="v2")
    host = FastAPI()
    host.mount("/mcp/v2", fresh)
    async with mcp.mcp_lifespan(fresh):
        async with AsyncClient(transport=ASGITransport(app=host),
                               base_url="http://localhost") as client:
            yield client


@asynccontextmanager
async def paired_mcp_session():
    """Serve both public MCP surfaces on one app for direct contract comparisons."""
    team = mcp.build_mcp_app(resource_version="v1")
    directory = mcp.build_mcp_app(server=mcp.directory_mcp, resource_version="v2")
    host = FastAPI()
    host.mount("/mcp/v2", directory)
    host.mount("/mcp", team)
    async with mcp.mcp_lifespan(team):
        async with mcp.mcp_lifespan(directory):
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
        "clientInfo": {"name": "directory-test", "version": "1"},
    }, token, extra_headers, path=path)
    response = await _rpc(client, "tools/call", {"name": name, "arguments": args},
                          token, extra_headers, path=path)
    return mcp_text_result(name, response.json())


async def _modern_rpc(client: AsyncClient, method: str, params=None,
                      token: str = "opaque-test-token"):
    body_params = dict(params or {})
    body_params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "directory-test", "version": "1"},
    }
    return await client.post("http://localhost/mcp/v2/", json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": body_params,
    }, headers={
        **MCP_HEADERS,
        "Authorization": f"Bearer {token}",
        "MCP-Protocol-Version": "2026-07-28",
        "MCP-Method": method,
    })


async def test_v2_feature_flag_disables_mount_metadata_grants_and_catalog_route(
    monkeypatch, clients,
):
    monkeypatch.setenv("TREG_CLAUDE_CONNECTOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        disabled = create_app("all")
        mounts = [route.path for route in disabled.routes if isinstance(route, Mount)]
        assert "/mcp" in mounts
        assert "/mcp/v2" not in mounts

        async with AsyncClient(transport=ASGITransport(app=disabled),
                               base_url="http://registry") as client:
            metadata = await client.get("/.well-known/oauth-protected-resource/mcp/v2")
        assert metadata.status_code == 404
        assert "not enabled" in metadata.json()["detail"]

        resource = mcp_oauth.mcp_resource_url("v2")
        assert "not enabled" in auth_routes._wrong_resource(resource)

        direct = await clients.get("/catalog/call/tikhub.tiktok.video.comments?aweme_id=7")
        assert direct.status_code == 404
        assert "not enabled" in direct.json()["detail"]
    finally:
        get_settings.cache_clear()


async def test_v2_feature_flag_enables_mount_metadata_and_resource(monkeypatch):
    monkeypatch.setenv("TREG_CLAUDE_CONNECTOR_ENABLED", "true")
    get_settings.cache_clear()
    try:
        enabled = create_app("all")
        mounts = [route.path for route in enabled.routes if isinstance(route, Mount)]
        assert mounts.index("/mcp/v2") < mounts.index("/mcp")

        async with AsyncClient(transport=ASGITransport(app=enabled),
                               base_url="http://registry") as client:
            metadata = await client.get("/.well-known/oauth-protected-resource/mcp/v2")
            body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "slash-test", "version": "1"},
            }}
            challenges = [
                await client.post(path, json=body, headers=MCP_HEADERS)
                for path in ("/mcp/v2", "/mcp/v2/")
            ]
        assert metadata.status_code == 200
        assert metadata.json()["resource"].endswith("/mcp/v2/")
        for challenge in challenges:
            assert challenge.status_code == 401
            assert "/.well-known/oauth-protected-resource/mcp/v2" in \
                challenge.headers["www-authenticate"]

        resource = mcp_oauth.mcp_resource_url("v2")
        assert auth_routes._wrong_resource(resource) is None
    finally:
        get_settings.cache_clear()


async def test_v2_no_slash_path_rejects_a_v1_token_with_the_v2_challenge(monkeypatch):
    """Claude strips the final slash. That spelling must never fall through to the V1 mount."""
    monkeypatch.setenv("TREG_CLAUDE_CONNECTOR_ENABLED", "true")
    get_settings.cache_clear()
    try:
        enabled = create_app("all")
        token = mcp_oauth.make_access_token(
            user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url("v1"))
        async with AsyncClient(transport=ASGITransport(app=enabled),
                               base_url="http://registry") as client:
            response = await client.post("/mcp/v2", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/list",
            }, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"})
        assert response.status_code == 401
        assert 'error="invalid_token"' in response.headers["www-authenticate"]
        assert "/.well-known/oauth-protected-resource/mcp/v2" in \
            response.headers["www-authenticate"]
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("connector_enabled", ["true", "false"])
async def test_team_no_slash_path_answers_the_v1_challenge(monkeypatch, connector_enabled):
    """Claude's custom-connector check strips the final slash and does not follow redirects.

    A 307 to `/mcp/` reads to it as "server not found", so `/mcp` must answer the OAuth challenge
    itself, whether or not the V2 directory surface is enabled.
    """
    monkeypatch.setenv("TREG_CLAUDE_CONNECTOR_ENABLED", connector_enabled)
    get_settings.cache_clear()
    try:
        app = create_app("all")
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://registry") as client:
            responses = [
                await client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                              "params": {"protocolVersion": "2025-06-18",
                                                         "capabilities": {},
                                                         "clientInfo": {"name": "slash-test",
                                                                        "version": "1"}}},
                                  headers=MCP_HEADERS)
                for path in ("/mcp", "/mcp/")
            ]
        for response in responses:
            assert response.status_code == 401
            challenge = response.headers["www-authenticate"]
            assert "/.well-known/oauth-protected-resource" in challenge
            assert "/mcp/v2" not in challenge
    finally:
        get_settings.cache_clear()


async def test_v2_declares_exact_directory_contract():
    tools = {tool.name: tool for tool in await mcp.directory_mcp.list_tools()}
    # The six tools the directory listing was submitted with; a seventh is a change to that listing.
    assert list(tools) == [
        "catalog_search", "catalog_get", "catalog_call_read", "catalog_call_write",
        "balance", "catalog_request",
    ]
    expected_titles = {
        "catalog_search": "Search Treg Catalog",
        "catalog_get": "Get Catalog Endpoint",
        "catalog_call_read": "Call a Read Endpoint",
        "catalog_call_write": "Call a Write Endpoint",
        "balance": "Check Treg Balance",
        "catalog_request": "Request a Catalog Capability",
    }
    assert {name: tool.title for name, tool in tools.items()} == expected_titles
    assert {name: tool.annotations.title for name, tool in tools.items()} == expected_titles
    assert "my_tools" not in tools and "call" not in tools
    assert "review" not in mcp.directory_mcp.instructions
    assert "method" not in tools["catalog_call_read"].input_schema["properties"]
    assert "method" not in tools["catalog_call_write"].input_schema["properties"]
    assert "authorization_method" in tools["catalog_call_read"].input_schema["properties"]
    assert "authorization_method" in tools["catalog_call_write"].input_schema["properties"]
    for name in ("catalog_call_read", "catalog_call_write"):
        assert "result_state" not in tools[name].output_schema["properties"]
    for tool in tools.values():
        assert tool.output_schema and tool.output_schema.get("properties")
        assert not tool.output_schema.get("required")
    blob = " ".join(tool.description.lower() for tool in tools.values())
    for disallowed in ("use treg first", "official", "anthropic verified", "best provider"):
        assert disallowed not in blob


async def test_v2_does_not_advertise_or_serve_change_subscriptions():
    async with directory_session() as client:
        discovered = await _modern_rpc(client, "server/discover")
        listened = await _modern_rpc(client, "subscriptions/listen", {
            "notifications": {"toolsListChanged": True},
        })

    assert discovered.status_code == 200, discovered.text
    capabilities = discovered.json()["result"]["capabilities"]
    assert capabilities["tools"]["listChanged"] is False
    assert capabilities["prompts"]["listChanged"] is False
    assert capabilities["resources"] == {"listChanged": False, "subscribe": False}
    assert listened.status_code == 404, listened.text
    assert listened.json()["error"] == {
        "code": -32601, "message": "Method not found", "data": "subscriptions/listen",
    }


async def test_v2_does_not_expose_team_skills(monkeypatch):
    monkeypatch.setenv("TREG_MCP_SKILLS_ENABLED", "true")
    get_settings.cache_clear()
    try:
        assert get_settings().mcp_skills_enabled
        async with directory_session() as client:
            requests = (
                (_modern_rpc, "server/discover", None),
                (_rpc, "initialize", {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "directory-test", "version": "1"},
                }),
            )
            for rpc, handshake, params in requests:
                token = "opaque-test-token"
                hello = await rpc(client, handshake, params, token=token)
                assert "extensions" not in hello.json()["result"]["capabilities"]
                listed = await rpc(client, "resources/list", token=token)
                assert listed.json()["result"]["resources"] == []
                refused = await rpc(client, "skills/list", token=token)
                assert refused.json()["error"]["code"] == -32601
    finally:
        get_settings.cache_clear()


async def test_v2_annotations_separate_safe_and_unsafe_calls():
    tools = {tool.name: tool for tool in await mcp.directory_mcp.list_tools()}
    read = tools["catalog_call_read"].annotations
    write = tools["catalog_call_write"].annotations
    request = tools["catalog_request"].annotations
    assert read.read_only_hint is True and read.destructive_hint is False and read.open_world_hint is True
    assert write.read_only_hint is False and write.destructive_hint is True and write.open_world_hint is True
    assert request.read_only_hint is False and request.destructive_hint is False


async def test_v2_call_tools_enforce_catalog_method_class_before_calling_api():
    ctx = type("Ctx", (), {"headers": {"authorization": "Bearer test"}})()
    get_id = "tikhub.tiktok.video.comments"
    post_id = "dataforseo.web.page.audit"

    wrong_read = await mcp.directory_catalog_call_read(post_id, ctx=ctx)
    wrong_write = await mcp.directory_catalog_call_write(get_id, ctx=ctx)
    arbitrary = await mcp.directory_catalog_call_read("team-tool/private", ctx=ctx)

    assert "only GET, HEAD or OPTIONS" in wrong_read["error"]
    assert "only POST, PUT, PATCH or DELETE" in wrong_write["error"]
    assert arbitrary["error"].startswith("unknown endpoint")


async def test_v1_and_v2_access_tokens_are_not_interchangeable():
    v1_aud = mcp_oauth.mcp_resource_url("v1")
    v2_aud = mcp_oauth.mcp_resource_url("v2")
    v1 = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=v1_aud)
    v2 = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=v2_aud)

    assert mcp_oauth.read_access_token_any(v1, "v1") is not None
    assert mcp_oauth.read_access_token_any(v1, "v2") is None
    assert mcp_oauth.read_access_token_any(v2, "v2") is not None
    assert mcp_oauth.read_access_token_any(v2, "v1") is None
    assert mcp_oauth.mcp_resource_version(v1_aud.rstrip("/")) == "v1"
    assert mcp_oauth.mcp_resource_version(v2_aud.rstrip("/")) == "v2"


async def test_managed_api_key_authenticates_on_both_mcp_surfaces(clients):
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


async def test_v2_transport_challenges_with_v2_metadata():
    async with directory_session() as client:
        response = await _rpc(client, "tools/list")
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert "/.well-known/oauth-protected-resource/mcp/v2" in challenge
    assert mcp_oauth.DIRECTORY_SCOPE in challenge
    assert response.headers["cache-control"] == "no-store, no-transform"


async def test_v2_shared_catalog_details_balance_and_guidance_work_end_to_end(clients):
    token = clients.headers["X-Treg-Token"]
    async with directory_session() as client:
        search = await _call_tool(client, "catalog_search", {"query": "tiktok comments"}, token)
        endpoint = await _call_tool(client, "catalog_get", {
            "endpoint_id": "tikhub.tiktok.video.comments",
        }, token)
        balance = await _call_tool(client, "balance", {}, token)

    # a routed row whose children bill misses quotes no single price; its children do
    assert search["results"] and any(r.get("usd_per_call") is not None for r in search["results"])
    assert "catalog_call_read" in search["next"]
    assert "catalog_call_write" in search["next"]
    assert "then call(...)" not in search["next"]
    assert endpoint["endpoint"]["id"] == "tikhub.tiktok.video.comments"
    assert endpoint["endpoint"].get("cost")
    assert balance["team"] and balance["balance_micro"] is not None


async def test_team_and_directory_catalog_search_results_and_prices_match(clients):
    token = clients.headers["X-Treg-Token"]
    args = {"query": "tiktok comments", "limit": 5}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_search", args, token, path="/mcp/")
        directory = await _call_tool(client, "catalog_search", args, token)

    team_shared = {key: value for key, value in team.items() if key != "next"}
    directory_shared = {key: value for key, value in directory.items() if key != "next"}
    assert team_shared == directory_shared
    assert team["results"] and all("usd_per_call" in row for row in team["results"])
    assert team["next"].endswith("then call(...)")
    assert "catalog_call_read" in directory["next"]
    assert "catalog_call_write" in directory["next"]


async def test_team_and_directory_endpoint_details_and_balance_match(clients):
    from treg.application import catalog_stats
    from treg.infra.db import session_maker
    assert (await catalog_stats.refresh(session_maker))["caught_up"]
    token = clients.headers["X-Treg-Token"]
    endpoint_args = {"endpoint_id": "tikhub.tiktok.video.comments"}
    async with paired_mcp_session() as client:
        # Endpoint stats come through the stale-while-revalidate cache: a COLD read answers
        # `observed: None` and refreshes in the background, so two reads in a row can differ on
        # nothing but timing (CI, 2026-08-28). Warm it, then compare.
        from treg import api as A
        await _call_tool(client, "catalog_get", endpoint_args, token, path="/mcp/")
        await A.app.state.endpoint_observation_reader.wait_for_idle()
        team_endpoint = await _call_tool(
            client, "catalog_get", endpoint_args, token, path="/mcp/",
        )
        directory_endpoint = await _call_tool(client, "catalog_get", endpoint_args, token)
        team_balance = await _call_tool(client, "balance", {}, token, path="/mcp/")
        directory_balance = await _call_tool(client, "balance", {}, token)

    team_hint, *team_other_hints = team_endpoint.pop("hints")
    directory_hint, *directory_other_hints = directory_endpoint.pop("hints")
    assert team_endpoint == directory_endpoint
    assert team_endpoint["endpoint"]["id"] == endpoint_args["endpoint_id"]
    assert "`call`" in team_hint and "catalog_call_" not in team_hint
    assert "`catalog_call_read`" in directory_hint
    assert "`call`" not in directory_hint and "catalog_call_write" not in directory_hint
    assert all(label not in hint for hint in (team_hint, directory_hint) for label in ("V1", "V2"))
    assert all("X-Treg-Route-Max-Cost" not in hint for hint in (team_hint, directory_hint))
    assert team_other_hints == directory_other_hints
    assert any(hint.startswith("Top alternative: catalog_get(") for hint in directory_other_hints)
    assert team_balance == directory_balance


async def test_routed_catalog_get_explains_the_ceiling_on_both_surfaces(clients):
    from treg import api as A

    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "treg.people.email.find"}
    async with paired_mcp_session() as client:
        await _call_tool(client, "catalog_get", args, token, path="/mcp/")
        await A.app.state.endpoint_observation_reader.wait_for_idle()
        team = await _call_tool(client, "catalog_get", args, token, path="/mcp/")
        directory = await _call_tool(client, "catalog_get", args, token)
    team_hint, = team.pop("hints")
    directory_hint, = directory.pop("hints")
    assert team == directory
    assert "`call`" in team_hint and "catalog_call_" not in team_hint
    assert "`max_cost_usd`" in team_hint
    assert "`catalog_call_write`" in directory_hint and "catalog_call_read" not in directory_hint
    assert "`call`" not in directory_hint and "`max_cost_usd`" not in directory_hint
    for hint in (team_hint, directory_hint):
        assert "USD ceiling" in hint
        assert "`X-Treg-Route-Max-Cost` in `headers`" in hint
        assert "other routing controls in `headers`" in hint
        assert "V1" not in hint and "V2" not in hint


@pytest.mark.parametrize(("method", "tool"), [
    ("GET", "catalog_call_read"),
    ("HEAD", "catalog_call_read"),
    ("OPTIONS", "catalog_call_read"),
    ("POST", "catalog_call_write"),
    ("PUT", "catalog_call_write"),
    ("PATCH", "catalog_call_write"),
    ("DELETE", "catalog_call_write"),
])
def test_directory_catalog_get_names_the_tool_for_each_http_method(method, tool):
    ep = {"method": method, "provider": "example"}
    hint, = mcp._mcp_catalog_hints({}, ep, surface=mcp._DIRECTORY_SURFACE)
    tools = {"call", "catalog_call_read", "catalog_call_write"}
    assert {name for name in tools if f"`{name}`" in hint} == {tool}


async def test_only_the_team_surface_shows_a_rows_note(clients):
    """The directory surface returns what it was submitted with; `/mcp/` shows the row's note."""
    from treg.domain.catalog import store
    ep = next(e for e in store.load().endpoints
              if e.get("note") and e.get("platform") not in mcp._DIRECTORY_HIDDEN_PLATFORMS)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_get", {"endpoint_id": ep["id"]}, token, path="/mcp/")
        directory = await _call_tool(client, "catalog_get", {"endpoint_id": ep["id"]}, token)
    assert team["endpoint"]["note"] == ep["note"]
    assert directory["endpoint"]["id"] == ep["id"] and "note" not in directory["endpoint"]


async def test_team_and_directory_catalog_call_results_match_except_attribution(clients):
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
        directory = await _call_tool(client, "catalog_call_read", args, token)
    await audit.drain()

    assert team["call_id"] != directory["call_id"]
    assert {k: v for k, v in team.items() if k != "call_id"} == {
        k: v for k, v in directory.items() if k != "call_id"
    }
    assert team["status"] == 200
    assert team["body"]["auth"] == "Bearer PAIRED-KEY"
    assert team["body"]["headers"]["x-paired-test"] == "same"
    rows = (await clients.get("/calls")).json()
    assert {row["client"] for row in rows} == {"mcp", "claude-connector"}


async def test_team_and_directory_catalog_call_errors_match_or_keep_the_documented_boundary(clients):
    token = clients.headers["X-Treg-Token"]
    ambiguous = {
        "endpoint_id": "tikhub.tiktok.video.comments",
        "params": {"aweme_id": "7"},
        "query": {"aweme_id": "7"},
    }
    unknown = {"endpoint_id": "not.a.catalog.endpoint"}
    async with paired_mcp_session() as client:
        team_ambiguous = await _call_tool(client, "call", ambiguous, token, path="/mcp/")
        directory_ambiguous = await _call_tool(
            client, "catalog_call_read", ambiguous, token,
        )
        team_unknown = await _call_tool(client, "call", unknown, token, path="/mcp/")
        directory_unknown = await _call_tool(client, "catalog_call_read", unknown, token)

    assert team_ambiguous == directory_ambiguous
    assert "query string" in team_ambiguous["error"]
    assert team_unknown["error"] == directory_unknown["error"]
    assert team_unknown["did_you_mean"] == directory_unknown["did_you_mean"]
    assert "my_tools" in team_unknown["hint"]
    assert "my_tools" not in directory_unknown["hint"]
    assert "catalog endpoint id" in directory_unknown["hint"]


async def test_both_mcp_surfaces_preserve_oauth_remediation_fields(clients):
    token = clients.headers["X-Treg-Token"]
    args = {"endpoint_id": "instagram.x.hashtag-search"}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "call", args, token, path="/mcp/")
        directory = await _call_tool(client, "catalog_call_read", args, token)

    assert team["status"] == directory["status"] == 428
    assert team["body"] == directory["body"]
    detail = team["body"]["detail"]
    assert detail["error"] == "authorization_missing"
    assert detail["provider"] == "instagram"
    assert detail["required_authorization_method"] == "facebook-page"
    assert detail["required_capability"] == "page-tools"
    assert detail["cli_command"].endswith("--capability page-tools")


async def test_v2_search_and_catalog_request_keep_directory_attribution(clients):
    from sqlmodel import select

    from treg import audit
    from treg.infra.db import session_maker
    from treg.models import SearchMiss, ToolRequest

    token = clients.headers["X-Treg-Token"]
    async with directory_session() as client:
        miss = await _call_tool(client, "catalog_search", {
            "query": "zzzz-directory-only-miss",
        }, token)
        request = await _call_tool(client, "catalog_request", {
            "capability": "backlinks",   # a text the team surface answers with matches
        }, token)
    await audit.drain()

    assert miss["count"] == 0
    assert request["status"] == "received"
    assert "matches" not in request and "matches_note" not in request   # the submitted schema
    async with session_maker() as db:
        search_row = (await db.execute(select(SearchMiss))).scalars().one()
        request_row = (await db.execute(select(ToolRequest))).scalars().one()
    assert search_row.source == "claude-connector"
    assert request_row.source == "claude-connector"


async def test_v2_catalog_call_uses_shared_credentials_headers_errors_and_audit(clients):
    from treg import audit

    await clients.post("/secrets", json={"name": "tikhub", "value": "DIRECTORY-KEY"})
    token = clients.headers["X-Treg-Token"]
    async with directory_session() as client:
        result = await _call_tool(client, "catalog_call_read", {
            "endpoint_id": "tikhub.tiktok.video.comments",
            "params": {"aweme_id": "7"},
            "headers": {"X-Test-Header": "kept", "X-Treg-Token": "blocked"},
        }, token, {"X-Treg-Meta": "customer=directory_test"})
    await audit.drain()

    assert result["status"] == 200
    assert result["body"]["auth"] == "Bearer DIRECTORY-KEY"
    assert result["body"]["headers"]["x-test-header"] == "kept"
    assert result["body"]["headers"].get("x-treg-token") != "blocked"
    assert "cost_usd" not in result or result["cost_usd"] is None
    row = (await clients.get("/calls")).json()[0]
    assert row["client"] == "claude-connector"
    assert row["tags"] == {"customer": "directory_test"}


async def test_v2_metering_and_idempotency_use_the_shared_money_path(clients, monkeypatch):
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
            "idempotency_key": "directory-one-call",
        }
        before = await current_balance()
        async with directory_session() as client:
            first = await _call_tool(client, "catalog_call_read", args, token)
            second = await _call_tool(client, "catalog_call_read", args, token)
        after = await current_balance()

        assert first["status"] == 200 and first["cost_usd"] > 0
        assert second["status"] == 200 and second["replayed"] is True
        assert second["body"] == first["body"]
        assert before - after == round(first["cost_usd"] * 1_000_000)
    finally:
        get_settings.cache_clear()


async def test_v2_write_call_and_insufficient_balance_errors_use_shared_behavior(
    clients, monkeypatch,
):
    from sqlmodel import select

    from treg.infra.db import session_maker
    from treg.models import Org

    await clients.post("/secrets", json={"name": "dataforseo", "value": "user:password"})
    token = clients.headers["X-Treg-Token"]
    async with directory_session() as client:
        write = await _call_tool(client, "catalog_call_write", {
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
            refused = await _call_tool(client, "catalog_call_read", args, token)
            team = await _call_tool(client, "call", args, token, path="/mcp/")
        for answer in (refused, team):
            blob = json.dumps(answer)
            assert answer["status"] == 402
            assert "topup_url" not in blob and "http://" not in blob and "https://" not in blob
        assert refused["hint"] == "the team's prepaid balance is not enough for this call"
        assert team["hint"].startswith(refused["hint"])
        assert "Team → Billing" in team["hint"]
    finally:
        get_settings.cache_clear()


async def test_transports_reject_the_other_mcp_versions_token():
    v1 = mcp_oauth.make_access_token(user_id=1, org_id=1,
                                     audience=mcp_oauth.mcp_resource_url("v1"))
    v2 = mcp_oauth.make_access_token(user_id=1, org_id=1,
                                     audience=mcp_oauth.mcp_resource_url("v2"))
    async with directory_session() as client:
        assert (await _rpc(client, "tools/list", token=v1)).status_code == 401
        assert (await _rpc(client, "tools/list", token=v2)).status_code == 200

    team_mcp = mcp.build_mcp_app(resource_version="v1")
    host = FastAPI()
    host.mount("/mcp", team_mcp)
    async with mcp.mcp_lifespan(team_mcp):
        async with AsyncClient(transport=ASGITransport(app=host),
                               base_url="http://localhost") as client:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            wrong = await client.post("http://localhost/mcp/", json=body,
                                      headers={**MCP_HEADERS, "Authorization": f"Bearer {v2}"})
            right = await client.post("http://localhost/mcp/", json=body,
                                      headers={**MCP_HEADERS, "Authorization": f"Bearer {v1}"})
    assert wrong.status_code == 401
    assert right.status_code == 200


async def test_claude_origin_is_explicitly_allowed_and_unknown_origins_are_not():
    v1_origins = mcp._allowed_origins("v1")
    v2_origins = mcp._allowed_origins("v2")
    assert "https://claude.ai" not in v1_origins
    assert v2_origins.count("https://claude.ai") == 1
    assert "https://attacker.example" not in v2_origins

    token = mcp_oauth.make_access_token(user_id=1, org_id=1,
                                        audience=mcp_oauth.mcp_resource_url("v2"))
    async with directory_session() as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        allowed = await client.post("http://localhost/mcp/v2/", json=body, headers={
            **MCP_HEADERS, "Authorization": f"Bearer {token}", "Origin": "https://claude.ai",
        })
        blocked = await client.post("http://localhost/mcp/v2/", json=body, headers={
            **MCP_HEADERS, "Authorization": f"Bearer {token}",
            "Origin": "https://attacker.example",
        })
    assert allowed.status_code == 200
    assert blocked.status_code == 403


async def test_team_mcp_does_not_inherit_the_claude_origin_permission():
    token = mcp_oauth.make_access_token(user_id=1, org_id=1,
                                        audience=mcp_oauth.mcp_resource_url("v1"))
    team_mcp = mcp.build_mcp_app(resource_version="v1")
    host = FastAPI()
    host.mount("/mcp", team_mcp)
    async with mcp.mcp_lifespan(team_mcp):
        async with AsyncClient(transport=ASGITransport(app=host),
                               base_url="http://localhost") as client:
            response = await client.post("/mcp/", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/list",
            }, headers={
                **MCP_HEADERS, "Authorization": f"Bearer {token}",
                "Origin": "https://claude.ai",
            })
    assert response.status_code == 403


def test_transport_factory_refuses_a_server_audience_mismatch():
    with pytest.raises(ValueError, match="same public surface"):
        mcp.build_mcp_app(server=mcp.directory_mcp, resource_version="v1")
    with pytest.raises(ValueError, match="same public surface"):
        mcp.build_mcp_app(server=mcp.mcp, resource_version="v2")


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
            assert exposures[0][2]['call_id'] == first['call_id']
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
            directory = await _call_tool(client, 'catalog_call_read', {**args, 'idempotency_key': 'mark-v2'},
                                         clients.headers['X-Treg-Token'])
        assert team['hint'] == hints.mark_hint(team['call_id'])[1]
        assert 'hint' not in directory
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(('path', 'tool'), [('/mcp/', 'call'), ('/mcp/v2/', 'catalog_call_read')])
async def test_capacity_refusal_carries_no_sampled_hint(clients, monkeypatch, path, tool):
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
            result = await _call_tool(client, tool, {
                'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'},
            }, clients.headers['X-Treg-Token'], path=path)
        # treg's own account answered 402: treg's refusal, never the team's balance hint.
        assert result['status'] == 503 and result['whose_error'] == 'treg'
        assert result['body']['detail']['error'] == 'provider_capacity_unavailable'
        assert 'payment required' not in json.dumps(result) and 'hint' not in result
    finally:
        get_settings.cache_clear()


async def test_v2_shows_no_review_or_feedback_invitation(clients, monkeypatch):
    """V2 has no review or feedback tool, so a result must not ask for either."""
    from treg import hints
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    monkeypatch.setenv('TREG_PLATFORM_KEY_TIKHUB', 'SYNTHETIC-PLATFORM-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'tikhub')
    get_settings.cache_clear()
    monkeypatch.setattr(hints, 'sampled', lambda kind, ref: True)
    monkeypatch.setattr(call_service, 'relay', _fake_relay(200, b'{"data":{"items":[]}}'))
    args = {'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'}}
    try:
        async with paired_mcp_session() as client:
            team = await _call_tool(client, 'call', {**args, 'idempotency_key': 'team'},
                                    clients.headers['X-Treg-Token'], path='/mcp/')
            directory = await _call_tool(client, 'catalog_call_read', {**args, 'idempotency_key': 'v2'},
                                         clients.headers['X-Treg-Token'])
        assert team['hint'] == hints.review_hint(team['call_id'])
        assert directory['status'] == 200 and directory['call_id']
        assert 'hint' not in directory
    finally:
        get_settings.cache_clear()


def _generation_endpoint() -> dict:
    from treg.domain.catalog import store
    return next(ep for ep in store.load().endpoints
                if ep.get("platform") in mcp._DIRECTORY_HIDDEN_PLATFORMS and ep.get("method") == "POST")


async def test_v2_does_not_list_describe_or_call_generation_endpoints(clients):
    ep = _generation_endpoint()
    token = clients.headers["X-Treg-Token"]
    search = {"query": ep["name"] or ep["summary"], "limit": 25}
    async with paired_mcp_session() as client:
        team_search = await _call_tool(client, "catalog_search", search, token, path="/mcp/")
        team_get = await _call_tool(client, "catalog_get", {"endpoint_id": ep["id"]}, token, path="/mcp/")
        v2_search = await _call_tool(client, "catalog_search", search, token)
        v2_get = await _call_tool(client, "catalog_get", {"endpoint_id": ep["id"]}, token)
        v2_call = await _call_tool(client, "catalog_call_write", {"endpoint_id": ep["id"], "body": {}}, token)

    hidden = mcp._DIRECTORY_HIDDEN_PLATFORMS
    from treg.domain.catalog import store
    platform_of = {e["id"]: e.get("platform") for e in store.load().endpoints}
    assert any(platform_of.get(r["endpoint_id"]) in hidden for r in team_search["results"])
    assert team_get["endpoint"]["id"] == ep["id"]
    assert not any(platform_of.get(r["endpoint_id"]) in hidden for r in v2_search["results"])
    assert not any(j["capability"].split(".")[0] in hidden for j in v2_search.get("jobs") or [])
    if not v2_search["results"]:
        assert v2_search["hint"] == mcp._DIRECTORY_HIDDEN_NOTE
    assert mcp._DIRECTORY_HIDDEN_NOTE in v2_get["error"]
    assert mcp._DIRECTORY_HIDDEN_NOTE in v2_call["error"] and "status" not in v2_call


async def test_v2_holds_an_oauth_token_to_its_granted_scope():
    from treg.domain.identity import mcp_oauth
    token = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url("v2"),
                                        scope="treg:catalog treg:directory")
    async with directory_session() as client:
        for name, args in (("catalog_call_read", {"endpoint_id": "exa.search"}),
                           ("catalog_call_write", {"endpoint_id": "exa.search"}), ("balance", {})):
            out = await _call_tool(client, name, args, token)
            assert out.get("error") == "insufficient_scope", (name, out)


async def test_v2_challenges_a_missing_scope_and_confines_catalog_get():
    from treg.domain.identity import mcp_oauth
    token = mcp_oauth.make_access_token(user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url("v2"),
                                        scope="treg:catalog treg:directory")
    async with directory_session() as client:
        r = await _rpc(client, "tools/call", {"name": "catalog_call_read",
                                              "arguments": {"endpoint_id": "exa.search"}}, token)
        walked = await _call_tool(client, "catalog_get", {"endpoint_id": "../../orgs/1/balance"}, token)
    assert r.status_code == 403, r.text
    assert 'scope="treg:catalog treg:call treg:directory"' in r.headers["www-authenticate"]
    assert "balance_usd" not in json.dumps(walked)


@pytest.mark.parametrize(('path', 'tool', 'shown'), [('/mcp/', 'call', True),
                                                     ('/mcp/v2/', 'catalog_call_read', False)])
async def test_review_pending_hint_stays_off_the_directory_surface(clients, monkeypatch, path, tool, shown):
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
            result = await _call_tool(client, tool, {
                'endpoint_id': 'tikhub.tiktok.video.comments', 'params': {'aweme_id': '7'},
            }, clients.headers['X-Treg-Token'], path=path)
        assert result['status'] == 403
        assert (result.get('hint') == note) is shown
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(("kind", "status", "body", "endpoint", "method", "route", "guidance"), [
    ("miss", 400, b'{"error":true,"error_code":"NO_MATCH"}',
     "prospeo.people.email.find", "write", "treg.people.email.find", "try other providers automatically"),
    ("paid_miss", 200, b'{"results":[],"usage":{"credits":1}}',
     "tavily.web.search", "write", "treg.web.search", "try other providers automatically"),
    ("rate_limit", 429, b'{"error":"too many requests"}',
     "tomba.people.email.find", "read", "treg.people.email.find", "rate-limited"),
    ("outage", 503, b'{"error":"service unavailable"}',
     "tomba.people.email.find", "read", "treg.people.email.find", "automatic fallback"),
    ("success", 200, b'{"data":{"email":"person@example.com"}}',
     "tomba.people.email.find", "read", "treg.people.email.find", "Prefer it next time"),
])
async def test_call_result_guidance_matches_on_team_and_directory(
    clients, monkeypatch, kind, status, body, endpoint, method, route, guidance,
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
                team = await _call_tool(client, "call", args, token, path="/mcp/")
                directory = await _call_tool(client, f"catalog_call_{method}", args, token)
        finally:
            get_settings.cache_clear()

    assert "result_state" not in directory
    for result in (team, directory):
        assert result["status"] == status, result
        assert result["routed_tool"] == route and guidance in result["suggestion"]
        if kind != "success":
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


@pytest.mark.parametrize("kind", ["compare", "review"])
async def test_paid_2xx_miss_composes_invitation_on_team_and_stays_silent_on_directory(
    clients, monkeypatch, kind,
):
    from treg import analytics, hints
    from treg.application import compare
    from treg.application.call import service as call_service
    from treg.infra import kv

    from test_compare import _compare_on, _org_id, _seed
    from test_marketplace_call import _fake_relay

    with monkeypatch.context() as env:
        env.setenv("TREG_PLATFORM_KEY_TAVILY", "TEST-TAVILY-KEY")
        env.setenv("TREG_PLATFORM_PROVIDERS", "tavily")
        get_settings.cache_clear()
        events = []
        env.setattr(analytics, "capture", lambda *args, **kw: events.append((args, kw)))
        env.setattr(call_service, "relay", _fake_relay(200, b'{"results":[],"usage":{"credits":1}}'))
        cid = None
        if kind == "compare":
            _compare_on(env)
            env.setattr(hints, "sampled", lambda _kind, _ref: False)
            org_id = await _org_id(clients)
            await kv.store().set_flag(compare.ready_key(org_id), 60)
            cid = await _seed(org_id, first="a", call_ref="paired-empty-compare")
        else:
            env.setattr(hints, "sampled", lambda candidate, _ref: candidate == "review")

        base_args = {"endpoint_id": "tavily.web.search", "params": {"query": "example query", "include_usage": True}}
        token = clients.headers["X-Treg-Token"]
        try:
            async with paired_mcp_session() as client:
                team = await _call_tool(client, "call", {**base_args, "idempotency_key": f"team-{kind}"},
                                        token, path="/mcp/")
                directory = await _call_tool(client, "catalog_call_write",
                                             {**base_args, "idempotency_key": f"v2-{kind}"}, token)
        finally:
            get_settings.cache_clear()

    empty_prefix = "The provider returned no match. cost_usd shows what was billed."
    assert team["status"] == 200 and directory["status"] == 200
    assert team["result_state"] == "empty" and "result_state" not in directory
    assert team["cost_usd"] > 0 and directory["cost_usd"] > 0
    assert "try other providers automatically" in team["suggestion"]
    assert "try other providers automatically" in directory["suggestion"]
    assert directory["hint"] == empty_prefix
    assert "compare" not in directory
    if kind == "compare":
        assert team["compare"]["comparison_id"] == cid
        assert team["hint"] == f"{empty_prefix} {hints.compare_inline_hint(cid)}"
    else:
        assert "compare" not in team
        assert team["hint"] == f"{empty_prefix} {hints.review_hint(team['call_id'])}"

    attached = [a[2] for a, _ in events if a[1] == "hint_attached"]
    assert len(attached) == 1
    assert attached[0]["kind"] == kind and attached[0]["call_id"] == team["call_id"]
