"""Team MCP catalog_search BYOK / connected-account marking tests."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select
from starlette.requests import Request

from tests.conftest import verified_identity
from tests.test_mcp import _call_tool, mcp_session
from treg import crypto, mcp, mcp_connections as mc, oauth_providers
from treg.application.connect import _upsert_provider_extra_tools
from treg.application.call.resolve import QueryValues, _resolve_call, resolve_marketplace_target
from treg.application.call.types import ResolutionFailed
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.identity import mcp_oauth
from treg.domain.identity.access import require_member
from treg.infra import credential_cipher, db as db_mod
from treg.models import Membership, Org, Secret, Tool, User


async def _org_and_user(clients) -> tuple[User, int]:
    async with db_mod.session_maker() as db:
        user = (await db.execute(select(User))).scalars().first()
        org = (await db.execute(select(Org))).scalars().first()
        assert user is not None and org is not None
        return user, org.id


async def _caller(token):
    async with db_mod.session_maker() as db:
        return await require_member(
            Request({"type": "http", "headers": []}), x_treg_token=token,
            x_treg_org="", treg_session="", db=db,
        )


async def _resolve_catalog(ep, token, *, query=(), body=b""):
    async def read_body():
        return body

    return await resolve_marketplace_target(
        ep, method=ep["method"], query=QueryValues(query), has_body=bool(body),
        read_body=read_body, caller=await _caller(token), resolve_call=_resolve_call,
    )


def _mark_rows(connections, *endpoints, hint=None, billed=frozenset()):
    out: mcp.TeamSearchOut = {
        "query": "",
        "results": [
            {"endpoint_id": ep["id"], "provider": ep["provider"], "no_key_needed": False,
             "usd_per_call": catalog_store.load().advertised_usd(ep.get("cost"))}
            for ep in endpoints
        ],
    }
    if hint is not None:
        out["hint"] = hint
    mcp._mark_connected_rows(out, connections, billed_providers=billed)
    return out


async def _add_connected_tool(
    org_id: int,
    *,
    name: str,
    base_url: str,
    provider: str = "",
    authorization_method: str = "",
    secret_kind: str = "oauth",
    project_id: int | None = None,
    granted_scopes: str = "",
    resource_ref: str = "",
    expires_at: datetime | None = None,
    refreshable: bool | None = None,
) -> Tool:
    async with db_mod.session_maker() as db:
        secret = Secret(
            org_id=org_id,
            name=f"{name}-secret",
            kind=secret_kind,
            value=crypto.encrypt('{"access_token":"test-token"}' if secret_kind == "oauth" else "test-key"),
            provider=provider,
            authorization_method=authorization_method,
            granted_scopes=granted_scopes,
            resource_ref=resource_ref,
            expires_at=expires_at,
            refreshable=refreshable,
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
    headers = {"X-Treg-Token": token}
    cat = catalog_store.load()
    ep = cat.by_id["hunter.people.email.find"]
    hunter = oauth_providers.REGISTRY["hunter"]
    r = await clients.post("/tools", headers=clients.headers, json={
        "name": "mismatched-hunter",
        "base_url": "HTTPS://API.HUNTER.IO/v2/?ignored=1",
    })
    assert r.status_code == 200, r.text
    caller = await _caller(token)
    async with db_mod.session_maker() as db:
        with pytest.raises(ResolutionFailed) as exc:
            await _resolve_call(hunter.base_url + ep["path"], caller, db)
        assert exc.value.kind == "target_not_found"
    mcp._team_connections_cache.clear()

    async with mcp_session(clients) as client:
        args = {"query": "hunter email finder", "limit": 6, "added_within_days": 365}
        before = await _call_tool(client, "catalog_search", args, token)
        hunter_rows = [row for row in before["results"] if row.get("provider") == "hunter"]
        assert hunter_rows and all(not row.get("own_key") for row in hunter_rows)

        key = await clients.post("/secrets", headers=headers, json={"name": "hunter-key", "value": "test-key"})
        assert key.status_code == 200, key.text
        r = await clients.post("/tools", headers=headers, json={
            "name": "my-hunter", "base_url": hunter.base_url + "/", "secret_id": key.json()["id"],
        })
        assert r.status_code == 200, r.text
        call = await _resolve_catalog(ep, token, query=(("domain", "example.com"), ("full_name", "Example Person")))
        assert call.tier == "tool"
        assert call.tool.name == "my-hunter"
        mcp._team_connections_cache.clear()

        res = await _call_tool(client, "catalog_search", args, token)
        hunter_rows = [row for row in res["results"] if row.get("provider") == "hunter"]
        assert hunter_rows
        assert all(row.get("own_key") is True for row in hunter_rows)
        assert all(row["no_key_needed"] is True for row in hunter_rows)
        assert all(row["usd_per_call"] == 0.0 for row in hunter_rows)
        note = "Rows marked own_key use your team's connected account or key automatically."
        assert res["hint"] == f"{before['hint']}. {note}"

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

        conns_byok = mc.TeamConnections(org_id, "team", (
            mc.ConnectedTool(billed_service, mc._normalize_url(provider.base_url)[0],
                             mc._normalize_url(provider.base_url)[1],
                             (mc.ProviderGrant(1, billed_service, "", "env"),)),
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


async def test_shared_host_provider_collision_matches_runtime(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    cat = catalog_store.load()
    facebook = cat.by_id["facebook.facebook.page.posts"]
    ads = cat.by_id["meta-ads.accounts"]
    base = oauth_providers.REGISTRY["facebook"].base_url
    await _add_connected_tool(org_id, name="facebook", base_url=base, provider="facebook")
    mcp._team_connections_cache.clear()
    first = _mark_rows(await mcp._team_connections(token), facebook, ads)["results"]
    assert first[0]["own_key"] is True and not first[1].get("own_key")

    await _add_connected_tool(org_id, name="meta-ads", base_url=base + "/", provider="meta-ads")
    mcp._team_connections_cache.clear()
    for ep, query in ((facebook, (("page_id", "123"), ("fields", "id"))), (ads, (("fields", "id"),))):
        with pytest.raises(ResolutionFailed) as exc:
            await _resolve_catalog(ep, token, query=query)
        assert (exc.value.status_code, exc.value.kind) == (409, "target_ambiguous")
    rows = _mark_rows(await mcp._team_connections(token), facebook, ads)["results"]
    assert all(not row.get("own_key") for row in rows)


@pytest.mark.parametrize(
    ("name", "service", "marked"),
    [
        ("my-contactout", "contactout", True),
        ("contactout-hashed", "contactout", False),
        ("contactout-hashed", "contactout-hashed", True),
        ("filtrat-finder", "filtrat", False),
        ("filtrat-finder", "filtrat-finder", True),
        ("meta-ads-prod", "facebook", False),
        ("meta-ads-prod", "meta-ads", True),
    ],
)
async def test_manual_tool_name_on_shared_host(clients, name, service, marked):
    _, org_id = await _org_and_user(clients)
    provider = oauth_providers.REGISTRY[service]
    ep = next(e for e in catalog_store.load().endpoints
              if e["provider"] == service and not e.get("status") and not e.get("authorization_methods"))
    await _add_connected_tool(org_id, name=name, base_url=provider.base_url, secret_kind="env")
    mcp._team_connections_cache.clear()
    conns = await mcp._team_connections(clients.headers["X-Treg-Token"])
    row = _mark_rows(conns, ep)["results"][0]
    assert bool(row.get("own_key")) is marked
    if name == "my-contactout":
        caller = await _caller(clients.headers["X-Treg-Token"])
        async with db_mod.session_maker() as db:
            target = await _resolve_call(provider.base_url + ep["path"], caller, db)
        assert target.tool.name == name


def test_authorization_method_alternate_hosts_are_indexed():
    assert "instagram" in mc._providers_by_host()["graph.facebook.com"]


async def test_member_acl_hides_blocked_connected_tools_in_catalog_search(clients):
    _, org_id = await _org_and_user(clients)
    owner_tok = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.get("google-search-console")
    assert gsc is not None
    await _add_connected_tool(org_id, name="google-search-console", base_url=gsc.base_url, provider="google-search-console")
    r_other = await clients.post("/tools", headers=clients.headers,
                                 json={"name": "other-tool", "base_url": "https://api.example.com"})
    assert r_other.status_code == 200, r_other.text

    member_tok = await _restricted_member(clients, org_id, {"tool_access": ["other-tool"]})
    mcp._team_connections_cache.clear()

    async with mcp_session(clients) as client:
        owner_res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3},
                                     owner_tok)
        member_res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3},
                                      member_tok)
        assert any(r.get("own_key") is True for r in owner_res["results"])
        assert all(not r.get("own_key") for r in member_res["results"])
        assert all(r["no_key_needed"] is False for r in member_res["results"] if r.get("provider") == "google-search-console")


async def _restricted_member(clients, org_id, access):
    email = "restricted@example.com"
    member_tok = await verified_identity(clients, email)
    inv = await clients.post(f"/orgs/{org_id}/invites", json={"email": email, "role": "member"})
    assert inv.status_code == 200, inv.text
    acc = await clients.post("/invites/accept", headers={"X-Treg-Token": member_tok},
                             json={"code": inv.json()["code"]})
    assert acc.status_code == 200, acc.text
    members = (await clients.get(f"/orgs/{org_id}/members")).json()
    uid = next(m["user_id"] for m in members if m["email"] == email)
    patch = await clients.patch(f"/orgs/{org_id}/members/{uid}/access", json=access)
    assert patch.status_code == 200, patch.text
    return acc.json()["token"]


@pytest.mark.parametrize("acl", ["tool_access", "project_access"])
async def test_companion_tool_cannot_mark_blocked_main_host(clients, acl):
    token = clients.headers["X-Treg-Token"]
    owner, org_id = await _org_and_user(clients)
    ga = oauth_providers.REGISTRY["google-analytics"]
    companion = "google-analytics-admin"
    project = await clients.post(f"/orgs/{org_id}/projects", json={"name": "Analytics"})
    assert project.status_code == 200, project.text
    main = await _add_connected_tool(org_id, name=ga.service, provider=ga.service, base_url=ga.base_url,
                                     project_id=project.json()["id"])
    async with db_mod.session_maker() as db:
        secret = await db.get(Secret, main.bindings[0]["secret_id"])
        await _upsert_provider_extra_tools(ga, secret, main.name, owner.email, db)
        await db.commit()
    member_tok = await _restricted_member(clients, org_id, {acl: [companion] if acl == "tool_access" else []})
    ep = catalog_store.load().by_id["google-analytics.metadata"]
    args = (("property_id", "123"),)
    call = await _resolve_catalog(ep, token, query=args)
    assert call.tier == "tool" and call.tool.name == main.name
    with pytest.raises(ResolutionFailed) as exc:
        await _resolve_catalog(ep, member_tok, query=args)
    assert (exc.value.status_code, exc.value.kind) == (403, "tool_access_denied")

    mcp._team_connections_cache.clear()
    member = await mcp._team_connections(member_tok)
    assert [t.name for t in member.tools] == [companion]
    assert not _mark_rows(member, ep)["results"][0].get("own_key")


async def test_tier_two_requires_approved_host_without_a_provisioned_tool(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    cat = catalog_store.load()
    you = oauth_providers.REGISTRY["you"]
    dropleads = oauth_providers.REGISTRY["dropleads"]
    you_ep = cat.by_id["you.web.search"]
    drop_ep = cat.by_id["dropleads.people.email.find"]
    you_tool = await _add_connected_tool(org_id, name=you.service, provider=you.service, base_url=you.base_url,
                                         secret_kind="env")
    await _add_connected_tool(org_id, name=dropleads.service, provider=dropleads.service,
                              base_url=dropleads.base_url, secret_kind="env")
    call = await _resolve_catalog(you_ep, token, body=b'{"query":"example"}')
    assert call.tier == "credential" and call.upstream == "https://ydc-index.io/v1/search"

    mcp._team_connections_cache.clear()
    conns = await mcp._team_connections(token)
    rows = _mark_rows(conns, you_ep, drop_ep)["results"]
    assert rows[0]["own_key"] is True
    assert not rows[1].get("own_key")
    assert mc.endpoint_team_tool({**you_ep, "host": "unapproved.example"}, conns) is None
    async with db_mod.session_maker() as db:
        secret = await db.get(Secret, you_tool.bindings[0]["secret_id"])
        secret.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        await db.commit()
    mcp._team_connections_cache.clear()
    assert not _mark_rows(await mcp._team_connections(token), you_ep)["results"][0].get("own_key")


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
        return mc.TeamConnections(1, "team", (mc.ConnectedTool("tool", "https://example.com", "example.com"),))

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


async def test_url_collision_prefers_provider_oauth_tool_and_keeps_metered_price(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    billed_service = "x"
    provider = oauth_providers.REGISTRY[billed_service]
    cat = catalog_store.load()
    ep = next(e for e in cat.endpoints if e.get("provider") == billed_service and not e.get("status"))
    advertised = cat.advertised_usd(ep.get("cost")) or 0.01

    r = await clients.post("/tools", headers=clients.headers, json={
        "name": "manual-x",
        "base_url": provider.base_url,
    })
    assert r.status_code == 200, r.text
    connected = await _add_connected_tool(
        org_id, name=billed_service, base_url=provider.base_url, provider=billed_service, secret_kind="oauth",
    )
    oauth_id = connected.bindings[0]["secret_id"]
    async with db_mod.session_maker() as db:
        pasted = Secret(org_id=org_id, name="pasted-x", provider=billed_service,
                        kind="env", value=crypto.encrypt("test-key"))
        db.add(pasted)
        await db.flush()
        tool = await db.get(Tool, connected.id)
        tool.bindings = [{"secret_id": pasted.id, "location": "header", "name": "X-Secondary"}, *tool.bindings]
        pasted_id = pasted.id
        await db.commit()

    monkeypatch.setenv("TREG_OAUTH_BILLED_PROVIDERS", billed_service)
    get_settings.cache_clear()
    mcp._team_connections_cache.clear()
    try:
        conns = await mcp._team_connections(token)
        connected = mc.endpoint_team_tool(ep, conns)
        assert connected is not None and connected.name == billed_service
        assert [g.secret_id for g in connected.grants] == [pasted_id, oauth_id]
        assert mc.is_oauth_billed(connected, get_settings().oauth_billed_set)
        out: mcp.TeamSearchOut = {
            "query": billed_service,
            "results": [{"endpoint_id": ep["id"], "provider": billed_service,
                         "no_key_needed": False, "usd_per_call": advertised}],
        }
        mcp._mark_connected_rows(out, conns, billed_providers=get_settings().oauth_billed_set)
        assert out["results"][0]["own_key"] is True
        assert out["results"][0]["no_key_needed"] is True
        assert out["results"][0]["usd_per_call"] == advertised

        base, host = mc._normalize_url(provider.base_url)
        ambiguous = mc.TeamConnections(org_id, "team", (
            mc.ConnectedTool("manual-x-a", base, host),
            mc.ConnectedTool("manual-x-b", base, host),
        ))
        assert mc.endpoint_team_tool(ep, ambiguous) is None

        specific = mc.TeamConnections(org_id, "team", (
            mc.ConnectedTool(billed_service, base, host, (mc.ProviderGrant(1, billed_service, "", "oauth"),)),
            mc.ConnectedTool("manual-x-v2", f"{base}/2", host),
        ))
        assert mc.endpoint_team_tool(ep, specific) == specific.tools[1]
    finally:
        get_settings.cache_clear()


async def test_explicit_method_ranks_exact_provider_binding_id(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    provider = oauth_providers.REGISTRY["instagram"]
    ep = catalog_store.load().by_id["instagram.instagram.user.profile"]
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    manual = await clients.post("/secrets", json={"name": "manual-key", "value": "manual-value"})
    assert manual.status_code == 200, manual.text
    manual_id = manual.json()["id"]
    grant = dict(base_url=provider.base_url, provider=provider.service, authorization_method="instagram-login",
                 granted_scopes="instagram_business_basic", resource_ref="selected-account", refreshable=False)
    older = await _add_connected_tool(org_id, name="older-account", expires_at=past, **grant)
    newer = await _add_connected_tool(org_id, name="newer-account", **grant)
    newer_id = newer.bindings[0]["secret_id"]
    async with db_mod.session_maker() as db:
        tool = await db.get(Tool, newer.id)
        tool.bindings = [{"secret_id": manual_id, "location": "header", "name": "X-Secondary"}, *tool.bindings]
        sealed = (await db.get(Secret, newer_id)).value
        await db.commit()
    assert manual_id < older.bindings[0]["secret_id"] < newer_id
    call = await _resolve_catalog(ep, token, query=(("ig_user_id", "123"), ("fields", "id")))
    assert call.tier == "tool" and call.tool.name == newer.name

    def unexpected_open(*args, **kwargs):
        pytest.fail("GET /tools opened a credential")

    with monkeypatch.context() as patch:
        patch.setattr(credential_cipher, "unseal", unexpected_open)
        patch.setattr(crypto, "decrypt", unexpected_open)
        patch.setattr(crypto, "_fernet", unexpected_open)
        response = await clients.get("/tools")
        assert response.status_code == 200, response.text
        assert all(value not in response.text for value in (sealed, "test-token", "manual-value", "selected-account"))
        row = next(r for r in response.json() if r["name"] == newer.name)
        assert row["provider"] == "instagram"
        assert row["provider_grants"] == [{
            "secret_id": newer_id, "provider": "instagram", "authorization_method": "instagram-login",
            "secret_kind": "oauth", "granted_scopes": ["instagram_business_basic"],
            "has_resource_ref": True, "expired": False,
        }]
        assert "value" not in row and "resource_ref" not in row

        mcp._team_connections_cache.clear()
        conns = await mcp._team_connections(token)
        chosen = mc.endpoint_team_tool(ep, conns)
        assert chosen is not None and chosen.name == newer.name
        assert _mark_rows(conns, ep)["results"][0]["own_key"] is True


async def test_explicit_grant_readiness_checks_scopes_resource_and_expiry(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    ig = oauth_providers.REGISTRY["instagram"]
    cat = catalog_store.load()
    profile_ep = cat.by_id["instagram.instagram.user.profile"]
    insights_ep = cat.by_id["instagram.instagram.account.insights"]
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)

    async def _search_mark() -> tuple[dict, dict]:
        mcp._team_connections_cache.clear()
        conns = await mcp._team_connections(token)
        out: mcp.TeamSearchOut = {
            "query": "instagram",
            "results": [
                {"endpoint_id": profile_ep["id"], "provider": "instagram", "no_key_needed": False, "usd_per_call": 0.01},
                {"endpoint_id": insights_ep["id"], "provider": "instagram", "no_key_needed": False, "usd_per_call": 0.01},
            ],
        }
        mcp._mark_connected_rows(out, conns, billed_providers=frozenset())
        return out["results"][0], out["results"][1]

    # 1. Missing resource_ref -> neither endpoint is ready.
    tool = await _add_connected_tool(
        org_id,
        name="instagram",
        base_url=ig.base_url,
        provider="instagram",
        authorization_method="instagram-login",
        granted_scopes="instagram_business_basic instagram_business_manage_insights",
        resource_ref="",
    )
    prof, ins = await _search_mark()
    assert not prof.get("own_key") and prof["no_key_needed"] is False
    assert not ins.get("own_key") and ins["no_key_needed"] is False

    # 2. Resource selected, basic scope only -> profile ready, insights still blocked (428 scope required).
    async with db_mod.session_maker() as db:
        secret = await db.get(Secret, tool.bindings[0]["secret_id"])
        assert secret is not None
        secret.granted_scopes = "instagram_business_basic"
        secret.resource_ref = "17841400"
        await db.commit()
    prof, ins = await _search_mark()
    assert prof.get("own_key") is True and prof["no_key_needed"] is True and prof["usd_per_call"] == 0.0
    assert not ins.get("own_key") and ins["no_key_needed"] is False

    async with db_mod.session_maker() as db:
        secret = await db.get(Secret, tool.bindings[0]["secret_id"])
        assert secret is not None
        secret.expires_at = past
        secret.refreshable = False
        await db.commit()
    prof, ins = await _search_mark()
    assert not prof.get("own_key") and prof["no_key_needed"] is False

    async with db_mod.session_maker() as db:
        secret = await db.get(Secret, tool.bindings[0]["secret_id"])
        assert secret is not None
        secret.refreshable = True
        await db.commit()
    prof, ins = await _search_mark()
    assert prof.get("own_key") is True and prof["no_key_needed"] is True
    assert not ins.get("own_key")

    # 4. Second grant (facebook-page) carrying insights scopes satisfies insights per _provider_tool_grant order.
    await _add_connected_tool(
        org_id,
        name="instagram-page-tools",
        base_url="https://graph.facebook.com/v25.0",
        provider="instagram",
        authorization_method="facebook-page",
        granted_scopes="instagram_basic instagram_manage_insights pages_read_engagement",
        resource_ref="17841401",
    )
    prof, ins = await _search_mark()
    assert prof.get("own_key") is True and prof["no_key_needed"] is True
    assert ins.get("own_key") is True and ins["no_key_needed"] is True and ins["usd_per_call"] == 0.0


async def test_expired_non_refreshable_standard_oauth_tool_stays_unmarked(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.REGISTRY["google-search-console"]
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    tool = await _add_connected_tool(
        org_id,
        name="google-search-console",
        base_url=gsc.base_url,
        provider="google-search-console",
        expires_at=past,
        refreshable=False,
    )
    mcp._team_connections_cache.clear()
    async with mcp_session(clients) as client:
        res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3}, token)
        gsc_rows = [r for r in res["results"] if r.get("provider") == "google-search-console"]
        assert gsc_rows and all(not r.get("own_key") and r["no_key_needed"] is False for r in gsc_rows)

    async with db_mod.session_maker() as db:
        secret = await db.get(Secret, tool.bindings[0]["secret_id"])
        assert secret is not None
        secret.refreshable = None
        await db.commit()
    mcp._team_connections_cache.clear()
    async with mcp_session(clients) as client:
        res = await _call_tool(client, "catalog_search", {"query": "google search console", "limit": 3}, token)
        gsc_rows = [r for r in res["results"] if r.get("provider") == "google-search-console"]
        assert gsc_rows and all(r.get("own_key") is True and r["no_key_needed"] is True for r in gsc_rows)


async def test_undeclared_catalog_host_is_ignored(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    ga = oauth_providers.REGISTRY["google-analytics"]
    ep = {**catalog_store.load().by_id["google-analytics.metadata"], "host": "unapproved.example"}
    tool = await _add_connected_tool(org_id, name="manual-ga", base_url=ga.base_url, secret_kind="env")
    call = await _resolve_catalog(ep, token, query=(("property_id", "123"),))
    assert call.tier == "tool" and call.tool.name == tool.name
    mcp._team_connections_cache.clear()
    assert mc.endpoint_team_tool(ep, await mcp._team_connections(token)).name == tool.name


async def test_public_manual_tool_and_paused_routed_child(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    lever = oauth_providers.REGISTRY["lever"]
    cat = catalog_store.load()
    posting = cat.by_id["lever.postings.list"]
    eu = cat.by_id["lever.eu.postings.list"]
    routed = cat.by_id["treg.companies.jobs"]
    await _add_connected_tool(org_id, name="manual-lever", base_url=lever.base_url, secret_kind="env")
    await _add_connected_tool(org_id, name="lever-private-key", base_url="https://jobs.lever.co",
                              provider="lever", secret_kind="env")
    sites = (("site", "example"), ("mode", "json"))
    assert (await _resolve_catalog(posting, token, query=sites)).tier == "tool"
    mcp._team_connections_cache.clear()
    conns = await mcp._team_connections(token)
    rows = _mark_rows(conns, posting, eu, routed)["results"]
    assert rows[0]["own_key"] is True
    assert not rows[1].get("own_key")
    assert rows[2]["own_key"] is True and rows[2]["usd_per_call"] is None

    try:
        with monkeypatch.context() as patch:
            patch.setenv("TREG_PLATFORM_PROVIDERS", "lever")
            get_settings.cache_clear()
            assert (await _resolve_catalog(eu, token, query=sites)).tier == "anonymous"
            patch.setenv("TREG_PAUSED_PROVIDERS", "lever")
            get_settings.cache_clear()
            with pytest.raises(ResolutionFailed) as exc:
                await _resolve_catalog(posting, token, query=sites)
            assert (exc.value.status_code, exc.value.kind) == (503, "provider_paused")
            rows = _mark_rows(conns, posting, routed)["results"]
            assert all(not row.get("own_key") for row in rows)
    finally:
        get_settings.cache_clear()


async def test_oauth_cache_isolated_by_org_and_token_version(clients):
    user, org_id = await _org_and_user(clients)
    gsc = oauth_providers.REGISTRY["google-search-console"]
    tool = await _add_connected_tool(org_id, name=gsc.service, base_url=gsc.base_url, provider=gsc.service)
    async with db_mod.session_maker() as db:
        other = Org(name="Other team", slug="other-team")
        db.add(other)
        await db.flush()
        other_id = other.id
        db.add(Membership(user_id=user.id, org_id=other_id, role="owner", token_hash=""))
        await db.commit()

    def grant(team_id, version):
        return mcp_oauth.make_access_token(
            user_id=user.id, org_id=team_id, token_version=version,
            scope="treg:catalog treg:read", audience=mcp_oauth.mcp_resource_url("v1"),
        )

    mcp._team_connections_cache.clear()
    connected = grant(org_id, user.token_version)
    other_team = grant(other_id, user.token_version)
    async with mcp_session(clients) as client:
        args = {"query": "google search console", "limit": 3}
        before = await _call_tool(client, "catalog_search", args, connected)
        assert any(r.get("own_key") for r in before["results"])
        separate = await _call_tool(client, "catalog_search", args, other_team)
        assert separate["results"] and all(not r.get("own_key") for r in separate["results"])
        async with db_mod.session_maker() as db:
            await db.delete(await db.get(Tool, tool.id))
            current_user = await db.get(User, user.id)
            current_user.token_version += 1
            new_version = current_user.token_version
            await db.commit()
        rotated = grant(org_id, new_version)
        after = await _call_tool(client, "catalog_search", args, rotated)
        assert after["results"] and all(not r.get("own_key") for r in after["results"])


@pytest.mark.parametrize("hint", [None, "ranked by keywords only", "ranked by keywords only. "])
async def test_connected_hint_keeps_sentence_boundary(clients, hint):
    _, org_id = await _org_and_user(clients)
    hunter = oauth_providers.REGISTRY["hunter"]
    ep = catalog_store.load().by_id["hunter.people.email.find"]
    await _add_connected_tool(org_id, name="manual-hunter", base_url=hunter.base_url, secret_kind="env")
    mcp._team_connections_cache.clear()
    conns = await mcp._team_connections(clients.headers["X-Treg-Token"])
    out = _mark_rows(conns, ep, hint=hint)
    note = "Rows marked own_key use your team's connected account or key automatically."
    assert out["results"][0]["own_key"] is True
    assert out["hint"] == (f"ranked by keywords only. {note}" if hint else note)
