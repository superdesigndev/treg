"""Team MCP catalog_search BYOK / connected-account marking tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlmodel import select
from starlette.requests import Request

from tests.conftest import verified_identity
from tests.test_mcp import _call_tool, mcp_session
from tests.test_mcp_directory import _call_tool as _call_directory_tool, paired_mcp_session
from treg import api, crypto, mcp, oauth_providers
from treg.application.call.resolve import QueryValues, _resolve_call, resolve_marketplace_target
from treg.application.call.types import ResolutionFailed
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.identity import mcp_oauth, session
from treg.domain.identity.access import require_member
from treg.infra import db as db_mod
from treg.routers import call as call_router
from treg.models import CapabilityPin, Membership, Org, Secret, Tool, User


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
            host=urlsplit(base_url).netloc.lower(),
            bindings=[{"secret_id": secret.id, "as": "header", "name": "Authorization"}],
            project_id=project_id,
        )
        db.add(tool)
        await db.commit()
        await db.refresh(tool)
        return tool


_BATCH = "/catalog/endpoints/access"
_GSC = "google-search-console"
_X = "x.x.user.profile"
_FB = "facebook.facebook.page.posts"
_ADS = "meta-ads.accounts"
_HUNTER = "hunter.people.email.find"
_ROUTED = "treg.people.email.find"
_IG_PROFILE = "instagram.instagram.user.profile"
_IG_INSIGHTS = "instagram.instagram.account.insights"
_NOTE = "Rows marked own_key can use your team's connected account or key automatically."


async def _search(client, token, query, *, limit=25):
    out = await _call_tool(client, "catalog_search", {"query": query, "limit": limit}, token)
    assert out["results"], out
    return out


async def _search_row(client, token, endpoint_id, query=None):
    query = query or {
        _X: "your connected x account profile",
        _IG_PROFILE: "your instagram profile and follower counts",
        "you.web.search": "you search snippets",
    }.get(endpoint_id, endpoint_id)
    args = {"query": query, "limit": 25}
    if not endpoint_id.startswith("treg."):
        args["added_within_days"] = 365
    out = await _call_tool(client, "catalog_search", args, token)
    rows = {row["endpoint_id"]: row for row in out["results"]}
    assert endpoint_id in rows, (query, list(rows))
    return rows[endpoint_id]


async def _batch(clients, *ids, headers=None):
    response = await clients.post(_BATCH, headers=headers, json={"endpoint_ids": ids})
    assert response.status_code == 200, response.text
    return response.json()["results"]


def _assert_own_key(row, price=0.0):
    assert row["own_key"] is True
    assert row["no_key_needed"] is True
    assert row["usd_per_call"] == price


@pytest.mark.parametrize(("service", "query"), [(_GSC, "google search console"), ("google-analytics", "google analytics")])
async def test_connected_oauth_catalog_rows_mark_own_key_and_no_key_needed(clients, service, query):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]

    async with mcp_session(clients) as client:
        before = await _search(client, token, query, limit=4)
        before_rows = [r for r in before["results"] if r["provider"] == service]
        assert before_rows and all(not r["no_key_needed"] and "own_key" not in r for r in before_rows)

        provider = oauth_providers.REGISTRY[service]
        await _add_connected_tool(org_id, name=service, base_url=provider.base_url, provider=service)
        after = await _search(client, token, query, limit=4)
        after_rows = [r for r in after["results"] if r["provider"] == service]
        assert after_rows
        for row in after_rows:
            _assert_own_key(row)
        existing = (before.get("hint") or "").rstrip(". ")
        assert after["hint"] == (f"{existing}. {_NOTE}" if existing else _NOTE)


async def test_manual_byok_tool_marks_catalog_row_and_routed_parent(clients):
    token = clients.headers["X-Treg-Token"]
    _, org_id = await _org_and_user(clients)
    hunter = oauth_providers.REGISTRY["hunter"]
    headers = {"X-Treg-Token": token}
    member = await _restricted_member(clients, org_id, {"tool_access": []})
    async with mcp_session(clients) as client:
        before = await _search_row(client, token, _ROUTED, "find work email")
        assert "own_key" not in before

        await _add_connected_tool(org_id, name="manual-hunter", base_url=hunter.base_url + "/", secret_kind="env")
        _assert_own_key(await _search_row(client, token, _HUNTER, "hunter email finder"))
        _assert_own_key(await _search_row(client, token, _ROUTED, "find work email"), before["usd_per_call"])

        result = await _batch(clients, _HUNTER, _ROUTED, headers=headers)
        assert result[_HUNTER] == {"tier": "tool", "metered": False}
        assert result[_ROUTED] == {"tier": "routed", "metered": False, "own_key": True}

        assert "own_key" not in await _search_row(client, member, _ROUTED, "find work email")


async def test_x_tool_precedence_and_metering_use_actual_bindings(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    provider = oauth_providers.REGISTRY["x"]
    ep = catalog_store.load().by_id[_X]
    monkeypatch.setenv("TREG_OAUTH_BILLED_PROVIDERS", "x")
    get_settings.cache_clear()

    try:
        async with mcp_session(clients) as client:
            advertised = (await _search_row(client, token, _X))["usd_per_call"]
            assert advertised > 0
            manual = await _add_connected_tool(org_id, name="manual-x", base_url=provider.base_url, secret_kind="env")
            assert (await _resolve_catalog(ep, token)).tool.name == manual.name
            _assert_own_key(await _search_row(client, token, _X))

            connected = await _add_connected_tool(org_id, name="x", base_url=provider.base_url, provider="x")
            async with db_mod.session_maker() as db:
                tool = await db.get(Tool, connected.id)
                tool.bindings = [*manual.bindings, *tool.bindings]
                await db.commit()
            assert (await _resolve_catalog(ep, token)).tool.name == connected.name
            result = await _batch(clients, _X, headers={"X-Treg-Token": token})
            assert result[_X] == {"tier": "tool", "metered": True}
            _assert_own_key(await _search_row(client, token, _X), advertised)

            specific = await _add_connected_tool(
                org_id, name="manual-x-v2", base_url=provider.base_url + "/2", secret_kind="env",
            )
            assert (await _resolve_catalog(ep, token)).tool.name == specific.name
            _assert_own_key(await _search_row(client, token, _X))
    finally:
        monkeypatch.delenv("TREG_OAUTH_BILLED_PROVIDERS")
        get_settings.cache_clear()


async def test_shared_host_provider_collision_matches_runtime(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    base = oauth_providers.REGISTRY["facebook"].base_url
    facebook = await _add_connected_tool(org_id, name="facebook", base_url=base, provider="facebook")
    cat = catalog_store.load()
    examples = {
        _FB: (("page_id", "123"), ("fields", "id")),
        _ADS: (("fields", "id"),),
    }
    async with mcp_session(clients) as client:
        for endpoint_id, query in examples.items():
            call = await _resolve_catalog(cat.by_id[endpoint_id], token, query=query)
            assert call.tool.name == facebook.name
            _assert_own_key(await _search_row(client, token, endpoint_id))

        await _add_connected_tool(org_id, name="meta-ads", base_url=base + "/", provider="meta-ads")
        for endpoint_id, query in examples.items():
            with pytest.raises(ResolutionFailed) as exc:
                await _resolve_catalog(cat.by_id[endpoint_id], token, query=query)
            assert (exc.value.status_code, exc.value.kind) == (409, "target_ambiguous")
            assert "own_key" not in await _search_row(client, token, endpoint_id)


async def _restricted_member(clients, org_id, access):
    email = "restricted@example.com"
    member_tok = await verified_identity(clients, email)
    inv = await clients.post(f"/orgs/{org_id}/invites", json={"email": email, "role": "member"})
    assert inv.status_code == 200, inv.text
    acc = await clients.post("/invites/accept", headers={"X-Treg-Token": member_tok}, json={"code": inv.json()["code"]})
    assert acc.status_code == 200, acc.text
    members = (await clients.get(f"/orgs/{org_id}/members")).json()
    uid = next(m["user_id"] for m in members if m["email"] == email)
    patch = await clients.patch(f"/orgs/{org_id}/members/{uid}/access", json=access)
    assert patch.status_code == 200, patch.text
    return acc.json()["token"]


@pytest.mark.parametrize("acl", ["tool_access", "project_access"])
async def test_member_acl_blocks_connected_tools(clients, acl):
    token = clients.headers["X-Treg-Token"]
    _, org_id = await _org_and_user(clients)
    ga = oauth_providers.REGISTRY["google-analytics"]
    endpoint_id = "google-analytics.metadata"
    ep = catalog_store.load().by_id[endpoint_id]
    project = await clients.post(f"/orgs/{org_id}/projects", json={"name": "Analytics"})
    assert project.status_code == 200, project.text
    main = await _add_connected_tool(
        org_id, name=ga.service, provider=ga.service, base_url=ga.base_url, project_id=project.json()["id"],
    )
    await _add_connected_tool(
        org_id, name="analytics-admin", provider=ga.service, base_url="https://analyticsadmin.googleapis.com",
    )
    member = await _restricted_member(clients, org_id, {acl: ["analytics-admin"] if acl == "tool_access" else []})
    query = (("property_id", "123"),)
    assert (await _resolve_catalog(ep, token, query=query)).tool.name == main.name
    with pytest.raises(ResolutionFailed) as exc:
        await _resolve_catalog(ep, member, query=query)
    assert (exc.value.status_code, exc.value.kind) == (403, "tool_access_denied")

    async with mcp_session(clients) as client:
        _assert_own_key(await _search_row(client, token, endpoint_id))
        assert "own_key" not in await _search_row(client, member, endpoint_id)
    restricted = await _batch(clients, endpoint_id, headers={"X-Treg-Token": member})
    assert restricted[endpoint_id] == {"tier": "restricted", "metered": False}


async def test_tagged_secret_can_serve_approved_alternate_host(clients):
    _, org_id = await _org_and_user(clients)
    endpoint_id = "you.web.search"
    you = oauth_providers.REGISTRY["you"]
    await _add_connected_tool(org_id, name=you.service, base_url=you.base_url, provider=you.service, secret_kind="env")
    token = clients.headers["X-Treg-Token"]
    ep = catalog_store.load().by_id[endpoint_id]
    call = await _resolve_catalog(ep, token, body=b'{"query":"example"}')
    assert call.tier == "credential" and call.upstream == "https://ydc-index.io/v1/search"
    async with mcp_session(clients) as client:
        _assert_own_key(await _search_row(client, token, endpoint_id))
    result = await _batch(clients, endpoint_id, headers={"X-Treg-Token": token})
    assert result[endpoint_id] == {"tier": "credential", "metered": False}


async def test_explicit_grant_readiness_checks_scopes_resource_and_expiry(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    ig = oauth_providers.REGISTRY["instagram"]
    cat = catalog_store.load()
    tool = await _add_connected_tool(
        org_id, name=ig.service, base_url=ig.base_url, provider=ig.service, authorization_method="instagram-login",
        granted_scopes="instagram_business_basic instagram_business_manage_insights", refreshable=False,
    )
    sid = tool.bindings[0]["secret_id"]
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)

    async def update(**changes):
        async with db_mod.session_maker() as db:
            secret = await db.get(Secret, sid)
            for name, value in changes.items():
                setattr(secret, name, value)
            await db.commit()

    async def assert_refusal(client, endpoint_id, code):
        args = (("ig_user_id", "123"), ("fields", "id"), ("metric", "reach"))
        with pytest.raises(ResolutionFailed) as exc:
            await _resolve_catalog(cat.by_id[endpoint_id], token, query=args)
        assert (exc.value.status_code, exc.value.detail["error"]) == (428, code)
        row = await _search_row(client, token, endpoint_id)
        assert "own_key" not in row and row["no_key_needed"] is False

    async with mcp_session(clients) as client:
        await assert_refusal(client, _IG_PROFILE, "authorization_resource_required")
        await assert_refusal(client, _IG_INSIGHTS, "authorization_resource_required")
        await update(resource_ref="17841400", granted_scopes="instagram_business_basic")
        _assert_own_key(await _search_row(client, token, _IG_PROFILE))
        await assert_refusal(client, _IG_INSIGHTS, "authorization_scope_required")
        await update(expires_at=past)
        await assert_refusal(client, _IG_PROFILE, "authorization_expired")

        await update(refreshable=True)
        _assert_own_key(await _search_row(client, token, _IG_PROFILE))
        await assert_refusal(client, _IG_INSIGHTS, "authorization_scope_required")

        await _add_connected_tool(
            org_id, name="instagram-page-tools", base_url=ig.profile_for_authorization("facebook-page").base_url,
            provider=ig.service, authorization_method="facebook-page",
            granted_scopes="instagram_basic instagram_manage_insights pages_read_engagement", resource_ref="17841401",
        )
        _assert_own_key(await _search_row(client, token, _IG_INSIGHTS))


async def test_explicit_grant_selection_uses_provider_binding_on_multi_binding_tool(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    ig = oauth_providers.REGISTRY["instagram"]
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    manual = await clients.post("/secrets", json={"name": "manual-key", "value": "manual-value"})
    assert manual.status_code == 200, manual.text
    grant = dict(base_url=ig.base_url, provider=ig.service, authorization_method="instagram-login",
                 granted_scopes="instagram_business_basic", resource_ref="selected-account", refreshable=False)
    await _add_connected_tool(org_id, name="older-account", expires_at=past, **grant)
    newer = await _add_connected_tool(org_id, name="newer-account", **grant)
    async with db_mod.session_maker() as db:
        tool = await db.get(Tool, newer.id)
        tool.bindings = [{"secret_id": manual.json()["id"], "location": "header", "name": "X-Secondary"}, *tool.bindings]
        await db.commit()
    ep = catalog_store.load().by_id[_IG_PROFILE]
    resolved = await _resolve_catalog(ep, token, query=(("ig_user_id", "123"), ("fields", "id")))
    assert resolved.tool.name == newer.name

    async with mcp_session(clients) as client:
        _assert_own_key(await _search_row(client, token, _IG_PROFILE))

    # The same grant can serve tier 2 when the tool has been removed.
    async with db_mod.session_maker() as db:
        for tool in (await db.execute(select(Tool).where(Tool.org_id == org_id))).scalars():
            await db.delete(tool)
        await db.commit()
    result = await _batch(clients, _IG_PROFILE, _IG_INSIGHTS, headers={"X-Treg-Token": token})
    assert result[_IG_PROFILE] == {"tier": "credential", "metered": False}
    assert result[_IG_INSIGHTS] == {"tier": "none", "metered": False}


async def test_expired_non_refreshable_standard_oauth_tool_stays_unmarked(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.REGISTRY[_GSC]
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    tool = await _add_connected_tool(
        org_id, name=_GSC, base_url=gsc.base_url, provider=_GSC, expires_at=past, refreshable=False,
    )
    async with mcp_session(clients) as client:
        args = {"query": "google search console", "limit": 3}
        res = await _call_tool(client, "catalog_search", args, token)
        gsc_rows = [row for row in res["results"] if row["provider"] == _GSC]
        assert gsc_rows and all("own_key" not in row and not row["no_key_needed"] for row in gsc_rows)

        async with db_mod.session_maker() as db:
            secret = await db.get(Secret, tool.bindings[0]["secret_id"])
            secret.refreshable = None
            secret.value = crypto.encrypt(
                '{"access_token":"test-token","refresh_token":"refresh","client_id":"client","client_secret":"secret"}',
            )
            await db.commit()
        res = await _call_tool(client, "catalog_search", args, token)
        gsc_rows = [row for row in res["results"] if row["provider"] == _GSC]
        assert gsc_rows
        for row in gsc_rows:
            _assert_own_key(row)


async def test_oauth_scope_and_org_isolation_and_directory_search(clients):
    user, org_id = await _org_and_user(clients)
    gsc = oauth_providers.REGISTRY[_GSC]
    await _add_connected_tool(org_id, name=_GSC, base_url=gsc.base_url, provider=_GSC)
    async with db_mod.session_maker() as db:
        other = Org(name="Other team", slug="other-team")
        db.add(other)
        await db.flush()
        other_id = other.id
        db.add(Membership(user_id=user.id, org_id=other_id, role="owner", token_hash=""))
        await db.commit()

    def grant(team_id, scope, version="v1"):
        return mcp_oauth.make_access_token(
            user_id=user.id, org_id=team_id, token_version=user.token_version,
            scope=scope, audience=mcp_oauth.mcp_resource_url(version),
        )

    v2_tools = {tool.name: tool for tool in await mcp.directory_mcp.list_tools()}
    assert "own_key" not in str(v2_tools["catalog_search"].output_schema)
    t = "treg:catalog treg:read"
    args = {"query": "google search console", "limit": 3}
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_search", args, grant(org_id, t))
        legacy = await _call_tool(client, "catalog_search", args, grant(org_id, ""))
        assert any(row.get("own_key") for row in team["results"])
        assert any(row.get("own_key") for row in legacy["results"])
        no_scope = await _call_tool(client, "catalog_search", args, grant(org_id, "treg:catalog treg:call"))
        other_team = await _call_tool(client, "catalog_search", args, grant(other_id, t))
        directory = await _call_directory_tool(client, "catalog_search", args, grant(org_id, t, "v2"))
    for out in (no_scope, other_team, directory):
        assert out["results"] and all("own_key" not in row for row in out["results"])


async def test_batch_isolates_paused_ambiguous_and_unknown_endpoints(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    base = oauth_providers.REGISTRY["facebook"].base_url
    await _add_connected_tool(org_id, name="facebook", base_url=base, provider="facebook")
    await _add_connected_tool(org_id, name="meta-ads", base_url=base, provider="meta-ads")
    hunter = oauth_providers.REGISTRY["hunter"]
    await _add_connected_tool(org_id, name="hunter", base_url=hunter.base_url, secret_kind="env")
    monkeypatch.setenv("TREG_PAUSED_PROVIDERS", "x")
    get_settings.cache_clear()
    try:
        unknown = "missing.endpoint.id"
        for endpoint_id, status in ((_FB, 409), (_X, 503), (unknown, 404)):
            assert (await clients.get(f"/catalog/endpoints/{endpoint_id}/access")).status_code == status
        assert await _batch(clients, _FB, _X, unknown, _HUNTER, _HUNTER) == {
            _FB: {"tier": "none", "metered": False},
            _X: {"tier": "none", "metered": False},
            unknown: {"tier": "none", "metered": False},
            _HUNTER: {"tier": "tool", "metered": False},
        }
    finally:
        monkeypatch.delenv("TREG_PAUSED_PROVIDERS")
        get_settings.cache_clear()


async def test_access_batch_preserves_public_and_paused_route_behavior(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    lever = oauth_providers.REGISTRY["lever"]
    await _add_connected_tool(org_id, name="manual-lever", base_url=lever.base_url, secret_kind="env")
    await _add_connected_tool(org_id, name="lever-key", base_url="https://jobs.lever.co",
                              provider="lever", secret_kind="env")
    direct, eu, routed = "lever.postings.list", "lever.eu.postings.list", "treg.companies.jobs"
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TREG_PLATFORM_PROVIDERS", "lever")
            get_settings.cache_clear()
            access = await _batch(clients, direct, eu, routed)
            assert access[direct] == {"tier": "tool", "metered": False}
            assert access[eu] == {"tier": "anonymous", "metered": False}
            assert access[routed] == {"tier": "routed", "metered": False, "own_key": True}

            patch.setenv("TREG_PAUSED_PROVIDERS", "lever")
            get_settings.cache_clear()
            paused = await _batch(clients, direct, routed)
            assert paused[direct] == {"tier": "none", "metered": False}
            assert not paused[routed].get("own_key")
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("payload", [{}, {"endpoint_ids": "x"}, {"endpoint_ids": [1]},
                                     {"endpoint_ids": [""]}, {"endpoint_ids": ["x"] * 51}])
async def test_access_batch_validates_payload(clients, payload):
    response = await clients.post(_BATCH, json=payload)
    assert response.status_code == 422, response.text


async def test_access_batch_auth_and_org_scoping(clients):
    user, org_id = await _org_and_user(clients)
    hunter = oauth_providers.REGISTRY["hunter"]
    await _add_connected_tool(org_id, name="hunter", base_url=hunter.base_url, secret_kind="env")
    org = (await clients.get("/orgs")).json()[0]["slug"]
    async with db_mod.session_maker() as db:
        db.add(Org(name="Different team", slug="different-team"))
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
        body = {"endpoint_ids": [_HUNTER]}
        assert (await client.post(_BATCH, json=body)).status_code == 401
        identity = session.make_identity(user.id, token_version=user.token_version)
        headers = {"X-Treg-Token": identity, "X-Treg-Org": "different-team"}
        assert (await client.post(_BATCH, json=body, headers=headers)).status_code == 403
        headers["X-Treg-Org"] = org
        assert await _batch(client, _HUNTER, headers=headers) == {_HUNTER: {"tier": "tool", "metered": False}}
        assert not await _batch(client, headers=headers)


async def test_access_batch_reads_team_tools_and_secrets_once(clients):
    endpoints = (_X, _FB, _ADS, _HUNTER, _IG_PROFILE, _IG_INSIGHTS, _ROUTED)
    reads = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql = statement.lower()
        reads.extend(table for table in ("tool", "secret", "capabilitypin") if f"\nfrom {table} " in sql)

    engine = db_mod._engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert set(await _batch(clients, *endpoints)) == set(endpoints)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert reads == ["tool", "secret", "capabilitypin"]


async def test_direct_own_key_keeps_catalog_price_when_metered_fallback_is_offered(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    hunter = oauth_providers.REGISTRY["hunter"]
    await _add_connected_tool(org_id, name="manual-hunter", base_url=hunter.base_url, secret_kind="env")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HUNTER", "platform-hunter-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "hunter")
    get_settings.cache_clear()
    try:
        cat = catalog_store.load()
        ep = cat.by_id[_HUNTER]
        advertised = cat.advertised_usd(cat.cost_view(ep.get("cost"), "hunter") or {})
        assert advertised > 0
        assert await _batch(clients, _HUNTER) == {_HUNTER: {"tier": "tool", "metered": False, "fallback": True}}
        async with mcp_session(clients) as client:
            _assert_own_key(await _search_row(client, token, _HUNTER, "hunter email finder"), advertised)

        async with db_mod.session_maker() as db:
            org = await db.get(Org, org_id)
            org.own_key_fallback_disabled = True
            await db.commit()
        assert await _batch(clients, _HUNTER, headers={"X-Treg-Token": token}) == {
            _HUNTER: {"tier": "tool", "metered": False},
        }
        async with mcp_session(clients) as client:
            _assert_own_key(await _search_row(client, token, _HUNTER, "hunter email finder"), 0.0)
    finally:
        monkeypatch.delenv("TREG_PLATFORM_KEY_HUNTER", raising=False)
        monkeypatch.delenv("TREG_PLATFORM_PROVIDERS", raising=False)
        get_settings.cache_clear()


async def test_capability_pin_marks_pinned_away_own_key_endpoint_restricted(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    anymail = "anymailfinder.people.email.find"
    await _add_connected_tool(org_id, name="manual-hunter", base_url=oauth_providers.REGISTRY["hunter"].base_url,
                              secret_kind="env")
    await _add_connected_tool(org_id, name="manual-anymail",
                              base_url=oauth_providers.REGISTRY["anymailfinder"].base_url, secret_kind="env")
    async with db_mod.session_maker() as db:
        db.add(CapabilityPin(org_id=org_id, capability="people.email.find", provider="hunter"))
        await db.commit()

    assert await _batch(clients, _HUNTER, anymail) == {
        _HUNTER: {"tier": "tool", "metered": False},
        anymail: {"tier": "restricted", "metered": False},
    }
    async with mcp_session(clients) as client:
        _assert_own_key(await _search_row(client, token, _HUNTER, "hunter email finder"))
        pinned_away = await _search_row(client, token, anymail, "anymailfinder email finder")
        assert "own_key" not in pinned_away and pinned_away["no_key_needed"] is False


async def test_end_user_session_omits_team_connected_annotations(clients):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.REGISTRY[_GSC]
    await _add_connected_tool(org_id, name=_GSC, base_url=gsc.base_url, provider=_GSC)
    async with mcp_session(clients) as client:
        team_out = await _search(client, token, "google search console", limit=4)
        assert any(row.get("own_key") for row in team_out["results"] if row["provider"] == _GSC)

        for header_val in ("cust_42", ""):
            client.headers["X-Treg-End-User"] = header_val
            try:
                end_user_out = await _search(client, token, "google search console", limit=4)
            finally:
                client.headers.pop("X-Treg-End-User", None)
            gsc_rows = [row for row in end_user_out["results"] if row["provider"] == _GSC]
            assert gsc_rows and all("own_key" not in row and not row["no_key_needed"] for row in gsc_rows)
            assert _NOTE not in end_user_out.get("hint", "")


async def test_mcp_search_fails_open_when_batch_is_unavailable(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.REGISTRY[_GSC]
    await _add_connected_tool(org_id, name=_GSC, base_url=gsc.base_url, provider=_GSC)

    async def unavailable(**kwargs):
        raise HTTPException(503, "access unavailable")

    monkeypatch.setattr(call_router, "get_catalog_endpoints_access", unavailable)
    async with mcp_session(clients) as client:
        out = await _search(client, token, "google search console", limit=4)
    assert all("own_key" not in row for row in out["results"])
    assert _NOTE not in out.get("hint", "")


async def test_per_org_token_skips_org_resolution_in_catalog_search(clients, monkeypatch):
    _, org_id = await _org_and_user(clients)
    created = await clients.post(f"/orgs/{org_id}/agents", json={"name": "Per-org search agent"})
    assert created.status_code == 200, created.text
    token = created.json()["token"]
    assert session.read_identity_claims(token) is None
    gsc = oauth_providers.REGISTRY[_GSC]
    await _add_connected_tool(org_id, name=_GSC, base_url=gsc.base_url, provider=_GSC)

    async def fail_resolve(_client):
        raise AssertionError("per-org token should not resolve org before /catalog/endpoints/access")

    monkeypatch.setattr(mcp, "_resolve_org", fail_resolve)
    async with mcp_session(clients) as client:
        out = await _search(client, token, "google search console", limit=4)
    assert any(row.get("own_key") for row in out["results"] if row["provider"] == _GSC)


async def test_routed_batch_access_skips_extra_route_db_sessions(clients, monkeypatch):
    from treg.application.call import route as route_mod

    def fail_session_maker():
        raise AssertionError("build_plan should reuse preloaded credentials without opening a DB session")

    monkeypatch.setattr(route_mod, "session_maker", fail_session_maker)
    assert set(await _batch(clients, _ROUTED, _HUNTER)) == {_ROUTED, _HUNTER}


async def test_mcp_search_fails_open_on_access_lookup_timeout(clients, monkeypatch):
    import asyncio

    _, org_id = await _org_and_user(clients)
    token = clients.headers["X-Treg-Token"]
    gsc = oauth_providers.REGISTRY[_GSC]
    await _add_connected_tool(org_id, name=_GSC, base_url=gsc.base_url, provider=_GSC)

    async def slow(**kwargs):
        await asyncio.sleep(0.2)
        return {}

    monkeypatch.setattr(mcp, "ACCESS_LOOKUP_TIMEOUT_S", 0.02)
    monkeypatch.setattr(call_router, "get_catalog_endpoints_access", slow)
    async with mcp_session(clients) as client:
        out = await _search(client, token, "google search console", limit=4)
    assert all("own_key" not in row for row in out["results"])
    assert _NOTE not in out.get("hint", "")
