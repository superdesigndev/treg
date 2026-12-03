"""Team MCP catalog_search BYOK / connected-account marking tests."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from sqlmodel import select

from tests.conftest import verified_identity
from tests.test_mcp import _call_tool, mcp_session
from treg import mcp, mcp_connections as mc, oauth_providers
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.identity import mcp_oauth
from treg.infra import db as db_mod
from treg.models import Org, Secret, Tool, User


async def _org_and_user(clients) -> tuple[User, int]:
    async with db_mod.session_maker() as db:
        user = (await db.execute(select(User))).scalars().first()
        org = (await db.execute(select(Org))).scalars().first()
        assert user is not None and org is not None
        return user, org.id


async def _add_connected_tool(
    org_id: int,
    *,
    name: str,
    base_url: str,
    provider: str = "",
    authorization_method: str = "",
    secret_kind: str = "oauth",
    project_id: int | None = None,
) -> Tool:
    async with db_mod.session_maker() as db:
        secret = Secret(
            org_id=org_id,
            name=f"{name}-secret",
            kind=secret_kind,
            value="enc:placeholder",
            provider=provider,
            authorization_method=authorization_method,
        )
        db.add(secret)
        await db.flush()
        tool = Tool(
            org_id=org_id,
            name=name,
            base_url=base_url,
            host=mc._normalize_url(base_url)[1],
            bindings=[{"secret_id": secret.id, "as": "header", "name": "Authorization"}],
            project_id=project_id,
        )
        db.add(tool)
        await db.commit()
        await db.refresh(tool)
        return tool


async def test_connected_oauth_catalog_rows_mark_own_key_and_no_key_needed(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]

    async with mcp_session(clients) as client:
        before = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 4}, token)
        gsc_before = [r for r in before["results"] if r.get("provider") == "google-search-console"]
        assert gsc_before
        assert all(r["no_key_needed"] is False for r in gsc_before)
        assert all(not r.get("own_key") for r in gsc_before)

    gsc = oauth_providers.get("google-search-console")
    assert gsc is not None
    await _add_connected_tool(org_id, name="google-search-console", base_url=gsc.base_url, provider="google-search-console")
    mcp._team_connections_cache.clear()

    async with mcp_session(clients) as client:
        after = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 4}, token)
        gsc_after = [r for r in after["results"] if r.get("provider") == "google-search-console"]
        assert gsc_after
        assert all(r.get("own_key") is True for r in gsc_after)
        assert all(r["no_key_needed"] is True for r in gsc_after)
        assert all(r["usd_per_call"] == 0.0 for r in gsc_after)
        assert "own_key" in (after.get("hint") or "")


async def test_manual_byok_tool_marks_catalog_row_and_routed_parent(clients):
    token = clients.headers["X-Treg-Token"]
    hunter = oauth_providers.get("hunter")
    assert hunter is not None
    # Uppercase scheme/host + trailing slash + query string must still match normalized provider root.
    r = await clients.post("/tools", headers=clients.headers, json={
        "name": "my-hunter",
        "base_url": "HTTPS://API.HUNTER.IO/v2/?ignored=1",
    })
    assert r.status_code == 200, r.text
    mcp._team_connections_cache.clear()

    async with mcp_session(clients) as client:
        res = await _call_tool(client, "catalog_search", {"query": "hunter email finder", "limit": 6}, token)
        hunter_rows = [row for row in res["results"] if row.get("provider") == "hunter"]
        assert hunter_rows
        assert all(row.get("own_key") is True for row in hunter_rows)
        assert all(row["no_key_needed"] is True for row in hunter_rows)
        assert all(row["usd_per_call"] == 0.0 for row in hunter_rows)

        # Routed row whose children include hunter must also report own_key=True and keep usd_per_call=None.
        cat = catalog_store.load()
        routed_id = next(
            ep["id"] for ep in cat.endpoints
            if ep.get("kind") == "routed"
            and any((cat.by_id.get(cid) or {}).get("provider") == "hunter" for cid in ep.get("routed_children") or ())
        )
        out: mcp.TeamSearchOut = {
            "query": "work email",
            "results": [{"endpoint_id": routed_id, "provider": "treg", "no_key_needed": False, "usd_per_call": None}],
        }
        conns = await mcp._team_connections(token)
        mcp._mark_connected_rows(out, conns, billed_providers=frozenset())
        assert out["results"][0]["own_key"] is True
        assert out["results"][0]["no_key_needed"] is True
        assert out["results"][0]["usd_per_call"] is None


async def test_oauth_billed_provider_keeps_metered_price_while_manual_byok_is_zero(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    billed_service = next(s for s, p in oauth_providers.REGISTRY.items() if p.platform_billed and p.base_url)
    provider = oauth_providers.REGISTRY[billed_service]
    cat = catalog_store.load()
    ep = next(e for e in cat.endpoints if e.get("provider") == billed_service and not e.get("status"))
    advertised = cat.advertised_usd(ep.get("cost")) or 0.01

    monkeypatch.setenv("TREG_OAUTH_BILLED_PROVIDERS", billed_service)
    get_settings.cache_clear()
    try:
        # Registry OAuth connect -> metered price preserved, own_key=True, no_key_needed=True.
        await _add_connected_tool(org_id, name=billed_service, base_url=provider.base_url,
                                  provider=billed_service, secret_kind="oauth")
        mcp._team_connections_cache.clear()
        out_oauth: mcp.TeamSearchOut = {
            "query": billed_service,
            "results": [{"endpoint_id": ep["id"], "provider": billed_service,
                         "no_key_needed": False, "usd_per_call": advertised}],
        }
        mcp._mark_connected_rows(out_oauth, await mcp._team_connections(token),
                                 billed_providers=get_settings().oauth_billed_set)
        assert out_oauth["results"][0]["own_key"] is True
        assert out_oauth["results"][0]["no_key_needed"] is True
        assert out_oauth["results"][0]["usd_per_call"] == advertised

        # Manual/pasted non-OAuth BYOK connect -> $0.0 even when TREG_OAUTH_BILLED_PROVIDERS includes service.
        conns_byok = mc.TeamConnections(org_id, "team", (
            mc.ConnectedTool(billed_service, mc._normalize_url(provider.base_url)[0],
                             mc._normalize_url(provider.base_url)[1], billed_service, "", "env"),
        ))
        out_byok: mcp.TeamSearchOut = {
            "query": billed_service,
            "results": [{"endpoint_id": ep["id"], "provider": billed_service,
                         "no_key_needed": False, "usd_per_call": advertised}],
        }
        mcp._mark_connected_rows(out_byok, conns_byok, billed_providers=get_settings().oauth_billed_set)
        assert out_byok["results"][0]["own_key"] is True
        assert out_byok["results"][0]["usd_per_call"] == 0.0
    finally:
        get_settings.cache_clear()


def test_shared_host_disambiguation_and_public_provider_guard():
    cat = catalog_store.load()
    fb_ep = next(e for e in cat.endpoints if e.get("provider") == "facebook" and not e.get("status"))
    meta_ep = next(e for e in cat.endpoints if e.get("provider") == "meta-ads" and not e.get("status"))
    fb_base, fb_host = mc._normalize_url(oauth_providers.REGISTRY["facebook"].base_url)

    # Bound to facebook provider -> matches facebook only, never meta-ads on the same graph.facebook.com host.
    conns_fb = mc.TeamConnections(1, "team", (
        mc.ConnectedTool("facebook", fb_base, fb_host, "facebook", "", "oauth"),
    ))
    assert mc.endpoint_team_tool(fb_ep, conns_fb) is not None
    assert mc.endpoint_team_tool(meta_ep, conns_fb) is None

    # Manual tool without secret.provider on shared host disambiguates by tool name prefix.
    conns_manual = mc.TeamConnections(1, "team", (
        mc.ConnectedTool("meta-ads-prod", fb_base, fb_host, None, None, None),
    ))
    assert mc.endpoint_team_tool(meta_ep, conns_manual) is not None
    assert mc.endpoint_team_tool(fb_ep, conns_manual) is None


async def test_member_acl_hides_blocked_connected_tools_in_catalog_search(clients):
    _, org_id = await _org_and_user(clients)
    owner_tok = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.get("google-search-console")
    assert gsc is not None
    await _add_connected_tool(org_id, name="google-search-console", base_url=gsc.base_url, provider="google-search-console")
    r_other = await clients.post("/tools", headers=clients.headers,
                                 json={"name": "other-tool", "base_url": "https://api.example.com"})
    assert r_other.status_code == 200, r_other.text

    # Invite a second member and restrict their tool_access to exclude google-search-console.
    member_tok = await verified_identity(clients, "restricted@example.com")
    inv = await clients.post(f"/orgs/{org_id}/invites", headers=clients.headers,
                             json={"email": "restricted@example.com", "role": "member"})
    assert inv.status_code == 200, inv.text
    acc = await clients.post("/invites/accept", headers={"X-Treg-Token": member_tok},
                             json={"code": inv.json()["code"]})
    assert acc.status_code == 200, acc.text
    members = (await clients.get(f"/orgs/{org_id}/members", headers=clients.headers)).json()
    member_uid = next(m["user_id"] for m in members if m["email"] == "restricted@example.com")
    patch = await clients.patch(f"/orgs/{org_id}/members/{member_uid}/access", headers=clients.headers,
                                json={"tool_access": ["other-tool"]})
    assert patch.status_code == 200, patch.text
    mcp._team_connections_cache.clear()

    async with mcp_session(clients) as client:
        owner_res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3},
                                     owner_tok)
        member_res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3},
                                      member_tok)
        assert any(r.get("own_key") is True for r in owner_res["results"])
        assert all(not r.get("own_key") for r in member_res["results"])
        assert all(r["no_key_needed"] is False for r in member_res["results"] if r.get("provider") == "google-search-console")


async def test_oauth_scope_gate_and_legacy_empty_scope(clients, monkeypatch):
    user, org_id = await _org_and_user(clients)
    gsc = oauth_providers.get("google-search-console")
    assert gsc is not None
    await _add_connected_tool(org_id, name="google-search-console", base_url=gsc.base_url, provider="google-search-console")

    reads = 0
    real_read = mc.read_connections

    async def counting_read(api, resolve_org):
        nonlocal reads
        reads += 1
        return await real_read(api, resolve_org)

    monkeypatch.setattr(mc, "read_connections", counting_read)

    def grant(version: str, scope: str) -> str:
        return mcp_oauth.make_access_token(
            user_id=user.id, org_id=org_id, scope=scope, audience=mcp_oauth.mcp_resource_url(version),
        )

    assert not mcp._may_read_team_connections(grant("v2", "treg:catalog treg:read"))
    assert not mcp._may_read_team_connections("")

    async with mcp_session(clients) as client:
        # Missing treg:read -> zero /tools reads and no own_key marking.
        no_read = grant("v1", "treg:catalog treg:call")
        res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3}, no_read)
        assert all(not r.get("own_key") for r in res["results"])
        assert reads == 0

        # Legacy empty scope -> treated as full BASE_SCOPES per mcp_oauth.mcp_permissions.
        legacy = grant("v1", "")
        res_legacy = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3}, legacy)
        assert any(r.get("own_key") is True for r in res_legacy["results"])
        assert reads == 1

        # Explicit treg:read shares the same OAuth cache key -> still 1 read.
        explicit = grant("v1", "treg:catalog treg:read")
        res_explicit = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3}, explicit)
        assert any(r.get("own_key") is True for r in res_explicit["results"])
        assert reads == 1


async def test_cache_singleflight_timeout_and_non_extending_negative_ttl():
    now = 100.0
    cache = mc.ConnectionCache(clock=lambda: now)
    calls = 0
    gate = asyncio.Event()

    async def slow_ok() -> mc.TeamConnections:
        nonlocal calls
        calls += 1
        await gate.wait()
        return mc.TeamConnections(1, "team", (mc.ConnectedTool("gsc", "https://example.com", "example.com", "gsc", "", "oauth"),))

    t1 = asyncio.create_task(cache.get("k1", slow_ok))
    t2 = asyncio.create_task(cache.get("k1", slow_ok))
    await asyncio.sleep(0)
    gate.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert calls == 1 and r1 == r2

    # Success TTL = 30s.
    now = 129.0
    await cache.get("k1", slow_ok)
    assert calls == 1
    now = 130.0
    await cache.get("k1", slow_ok)
    assert calls == 2

    # Failure TTL = 10s, strictly non-extending on repeated reads.
    fail_calls = 0

    async def failing_then_ok() -> mc.TeamConnections:
        nonlocal fail_calls
        fail_calls += 1
        if fail_calls == 1:
            return mc.TeamConnections(None, None, fail="timeout")
        return mc.TeamConnections(1, "team", ())

    now = 200.0
    first = await cache.get("k-fail", failing_then_ok)
    assert first.fail == "timeout" and fail_calls == 1
    now = 205.0
    second = await cache.get("k-fail", failing_then_ok)
    assert second.fail == "timeout" and fail_calls == 1
    now = 209.5
    third = await cache.get("k-fail", failing_then_ok)
    assert third.fail == "timeout" and fail_calls == 1
    # At t=210.0 (10s after initial failure at 200.0), cache MUST expire even though we read at 209.5.
    now = 210.0
    recovered = await cache.get("k-fail", failing_then_ok)
    assert recovered.fail is None and fail_calls == 2


async def test_read_connections_fails_open_on_timeout():
    @asynccontextmanager
    async def hanging_api():
        await asyncio.sleep(5)
        yield None  # pragma: no cover

    async def never_resolve(_client):
        return (None, None, None)

    orig_timeout = mc.INLINE_READ_TIMEOUT_S
    mc.INLINE_READ_TIMEOUT_S = 0.05
    try:
        res = await mc.read_connections(hanging_api(), never_resolve)
        assert res.fail == "timeout" and res.tools == ()
    finally:
        mc.INLINE_READ_TIMEOUT_S = orig_timeout


async def test_directory_v2_schema_and_search_stay_untouched(clients):
    _, org_id = await _org_and_user(clients)
    gsc = oauth_providers.get("google-search-console")
    assert gsc is not None
    await _add_connected_tool(org_id, name="google-search-console", base_url=gsc.base_url, provider="google-search-console")
    mcp._team_connections_cache.clear()

    v2_tools = {t.name: t for t in await mcp.directory_mcp.list_tools()}
    v1_tools = {t.name: t for t in await mcp.mcp.list_tools()}
    v2_schema_text = str(v2_tools["catalog_search"].output_schema)
    v1_schema_text = str(v1_tools["catalog_search"].output_schema)
    assert "own_key" not in v2_schema_text
    assert "own_key" in v1_schema_text
