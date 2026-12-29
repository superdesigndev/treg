"""Connections: what a registry connect produces beyond a raw token.

A connect that yields no callable tool is a dead end — the user consented and got nothing. So the
callback records provider/scopes/expiry, auto-provisions the provider's tool bound to the new
credential, and exposes resource discovery so the connection knows what it acts on.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json

import pytest
from httpx import AsyncClient, Response
from sqlmodel import select

from treg import api as A
from treg import crypto
from treg.application import connect as connect_use_cases
from treg.application.connect import _backfill_provider_extra_tools
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import HubTool, Membership, Secret, Tool
from conftest import verified_signup

# The test upstream serves /token, standing in for Google's token endpoint.
BYO = {
    "name": "plain", "client_id": "cid", "client_secret": "csec",
    "auth_uri": "http://provider/auth", "token_uri": "http://upstream/token",
    "scopes": ["https://www.googleapis.com/auth/webmasters.readonly"],
}


@pytest.fixture
def treg_google_app(monkeypatch):
    monkeypatch.setenv("TREG_GOOGLE_CLIENT_ID", "treg-google-cid")
    monkeypatch.setenv("TREG_GOOGLE_CLIENT_SECRET", "treg-google-csec")
    # Google Ads consents through a DEDICATED client (its developer token is welded to a separate
    # Cloud project), so it reads google_ads_client_id, NOT the shared one above. Set it here too or
    # the Ads connect tests can't build an app — they only passed locally by leaking a real .env value.
    monkeypatch.setenv("TREG_GOOGLE_ADS_CLIENT_ID", "treg-ads-cid")
    monkeypatch.setenv("TREG_GOOGLE_ADS_CLIENT_SECRET", "treg-ads-csec")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _connect_byo(clients: AsyncClient, **over) -> dict:
    """Drive a full BYO connect against the in-process upstream and return the status payload."""
    body = {**BYO, **over}
    state = (await clients.post("/oauth/start", json=body)).json()["state"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert cb.status_code == 200, cb.text
    return (await clients.get(f"/oauth/status/{state}")).json()


# ---- connection metadata -----------------------------------------------------------------
async def test_callback_records_granted_scopes_and_expiry(clients: AsyncClient):
    st = await _connect_byo(clients)
    conns = {c["id"]: c for c in (await clients.get("/connections")).json()}
    c = conns[st["secret_id"]]
    assert c["scopes"] == ["https://www.googleapis.com/auth/webmasters.readonly"]
    assert c["expires_at"] is not None  # exchange_code always stamps one
    assert c["refreshable"] is True  # the test upstream returns a refresh_token
    assert c["expiry_state"] == "fresh"


async def test_connections_never_leak_token_material(clients: AsyncClient):
    await _connect_byo(clients)
    body = (await clients.get("/connections")).text
    assert "access_token" not in body
    assert "refresh_token" not in body
    assert "client_secret" not in body


# ---- auto-provisioning -------------------------------------------------------------------
async def test_registry_connect_autoprovisions_a_callable_tool(clients: AsyncClient, treg_google_app):
    """The point: after consent the user can immediately make a real proxied call."""
    st = await _connect_byo(
        clients, provider="google-search-console", name="google-search-console",
    )
    assert st["status"] == "done"
    tools = {t["name"]: t for t in (await clients.get("/tools")).json()}
    tool = tools["google-search-console"]
    assert tool["base_url"] == "https://searchconsole.googleapis.com"
    assert tool["bindings"][0]["secret_id"] == st["secret_id"]
    assert tool["bindings"][0]["format"] == "Bearer {secret}"


async def test_reconnect_rebinds_instead_of_duplicating(clients: AsyncClient, treg_google_app):
    """Reconnecting updates the SAME connection and keeps one tool pointing at it — no duplicate
    tool, and no second credential for that account."""
    first = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    second = await _connect_byo(clients, provider="google-search-console", name="google-search-console",
                                connection_id=first["secret_id"])
    tools = [t for t in (await clients.get("/tools")).json() if t["name"] == "google-search-console"]
    assert len(tools) == 1, "reconnecting must rebind, not pile up duplicate tools"
    assert first["secret_id"] == second["secret_id"]
    assert tools[0]["bindings"][0]["secret_id"] == second["secret_id"]


async def test_byo_connect_provisions_no_tool(clients: AsyncClient):
    """Without a registry provider treg doesn't know the upstream, so it must not invent one."""
    await _connect_byo(clients)
    assert (await clients.get("/tools")).json() == []


async def test_discovery_refused_for_a_provider_that_cannot_discover(clients: AsyncClient):
    st = await _connect_byo(clients)  # BYO → no provider → no discovery
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 422


async def test_youtube_quota_discovery_returns_a_safe_error(clients: AsyncClient, treg_google_app, monkeypatch):
    st = await _connect_byo(clients, provider="youtube", name="youtube")
    async def quota_response(*args, **kwargs):
        return Response(403, json={"error": {
            "code": 403,
            "message": "The request cannot be completed because you have exceeded your quota.",
            "errors": [{"reason": "quotaExceeded", "domain": "youtube.quota"}],
        }})

    monkeypatch.setattr(A.app.state.http, "get", quota_response)
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 502
    assert r.json() == {"detail": {"code": "youtube_quota_exceeded"}}
    assert "exceeded your quota" not in r.text


async def test_google_analytics_discovery_lists_properties_from_every_page(
    clients: AsyncClient, treg_google_app, monkeypatch,
):
    from urllib.parse import parse_qs, urlsplit

    st = await _connect_byo(clients, provider="google-analytics", name="google-analytics")
    pages = {
        "": {"accountSummaries": [{"propertySummaries": [
            {"property": "properties/1", "displayName": "First"}]}], "nextPageToken": "p2"},
        "p2": {"accountSummaries": [{"propertySummaries": [
            {"property": "properties/2", "displayName": "Second"}]}]},
    }
    seen = []

    async def paged_response(url, *args, **kwargs):
        query = parse_qs(urlsplit(url).query)
        seen.append(query)
        return Response(200, json=pages[query.get("pageToken", [""])[0]])

    monkeypatch.setattr(A.app.state.http, "get", paged_response)
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["resources"]] == ["properties/1", "properties/2"]
    assert [q.get("pageToken") for q in seen] == [None, ["p2"]]
    assert all(q["pageSize"] == ["200"] for q in seen)


async def test_tag_manager_discovery_follows_page_tokens_without_a_page_size(
    clients: AsyncClient, treg_google_app, monkeypatch,
):
    from urllib.parse import parse_qs, urlsplit

    st = await _connect_byo(clients, provider="google-tag-manager", name="google-tag-manager")
    pages = {
        "": {"account": [{"path": "accounts/1", "name": "First"}], "nextPageToken": "p2"},
        "p2": {"account": [{"path": "accounts/2", "name": "Second"}]},
    }
    seen = []

    async def paged_response(url, *args, **kwargs):
        query = parse_qs(urlsplit(url).query)
        seen.append(query)
        return Response(200, json=pages[query.get("pageToken", [""])[0]])

    monkeypatch.setattr(A.app.state.http, "get", paged_response)
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["resources"]] == ["accounts/1", "accounts/2"]
    assert all("pageSize" not in q for q in seen)


def _graph_pages(routes: dict, seen: list):
    """A fake Graph host: `routes` maps a path plus its `after` cursor to one page."""
    from urllib.parse import parse_qs, urlsplit

    async def get(url, *args, **kwargs):
        seen.append(url)
        parts = urlsplit(url)
        after = parse_qs(parts.query).get("after", [""])[0]
        return Response(200, json=routes.get((parts.netloc, parts.path, after), {"data": []}))

    return get


async def test_meta_picker_follows_graph_paging_in_every_listing(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    _meta_test_provider(monkeypatch, "facebook")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    up = "http://upstream"
    seen: list = []
    routes = {
        ("upstream", "/me/accounts", ""): {
            "data": [{"id": "P1", "name": "One"}],
            "paging": {"next": f"{up}/me/accounts?fields=id%2Cname&limit=100&after=A&access_token=LEAK"},
        },
        ("upstream", "/me/accounts", "A"): {"data": [{"id": "P2", "name": "Two"}]},
        ("upstream", "/me/businesses", ""): {"data": [{
            "id": "B1",
            "owned_pages": {"data": [{"id": "P3", "name": "Three"}], "paging": {
                "next": f"{up}/B1/owned_pages?fields=id%2Cname&after=C&access_token=LEAK"}},
            "client_pages": {"data": [{"id": "P4", "name": "Four"}], "paging": {
                "next": "https://collector.example/B1/client_pages?after=D"}},
        }]},
        ("upstream", "/B1/owned_pages", "C"): {"data": [{"id": "P5", "name": "Five"}]},
    }
    monkeypatch.setattr(A.app.state.http, "get", _graph_pages(routes, seen))

    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert {x["id"] for x in r.json()["resources"]} == {"P1", "P2", "P3", "P4", "P5"}
    assert "limit=100" in seen[0]
    assert not [u for u in seen if "LEAK" in u or "collector.example" in u]


async def test_a_failed_nested_page_keeps_the_business_pages_already_read(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    import httpx

    _meta_test_provider(monkeypatch, "facebook")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    routes = {
        ("upstream", "/me/businesses", ""): {"data": [
            {"id": "B1",
             "owned_pages": {"data": [{"id": "P3", "name": "Three"}], "paging": {
                 "next": "http://upstream/B1/owned_pages?after=C"}},
             "client_pages": {"data": [{"id": "P4", "name": "Four"}]}},
            {"id": "B2", "owned_pages": {"data": [{"id": "P6", "name": "Six"}]}},
        ]},
    }
    fake = _graph_pages(routes, [])

    async def flaky(url, *args, **kwargs):
        if "/B1/owned_pages" in url:
            raise httpx.ReadTimeout("slow page")
        return await fake(url, *args, **kwargs)

    monkeypatch.setattr(A.app.state.http, "get", flaky)
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert {x["id"] for x in r.json()["resources"]} == {"P3", "P4", "P6"}


@pytest.mark.parametrize("second_page", ["http_error", "timeout"])
async def test_a_failed_business_page_keeps_the_businesses_already_read(
    clients: AsyncClient, treg_meta_app, monkeypatch, second_page,
):
    import httpx

    _meta_test_provider(monkeypatch, "facebook")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    routes = {
        ("upstream", "/me/businesses", ""): {
            "data": [{"id": "B1", "owned_pages": {"data": [
                {"id": "P3", "name": "Three", "access_token": "TOKEN-3"}]}}],
            "paging": {"next": "http://upstream/me/businesses?after=B"},
        },
    }
    fake = _graph_pages(routes, [])

    async def flaky(url, *args, **kwargs):
        if "/me/businesses" in url and "after=B" in url:
            if second_page == "timeout":
                raise httpx.ReadTimeout("slow page")
            return Response(500, json={"error": {"message": "boom"}})
        return await fake(url, *args, **kwargs)

    monkeypatch.setattr(A.app.state.http, "get", flaky)
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert {x["id"] for x in r.json()["resources"]} == {"P3"}

    picked = await clients.post(f"/connections/{st['secret_id']}/resource", json={
        "resource_ref": "P3", "resource_name": "Three",
    })
    assert picked.status_code == 200, picked.text


async def test_a_facebook_page_past_the_first_page_gets_its_page_token(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    _meta_test_provider(monkeypatch, "facebook")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    sid = st["secret_id"]
    seen: list = []
    routes = {
        ("upstream", "/me/accounts", ""): {
            "data": [{"id": "P1", "access_token": "TOKEN-1"}],
            "paging": {"next": "http://upstream/me/accounts?fields=id%2Caccess_token&after=A"},
        },
        ("upstream", "/me/accounts", "A"): {"data": [{"id": "P2", "access_token": "TOKEN-2"}]},
    }
    monkeypatch.setattr(A.app.state.http, "get", _graph_pages(routes, seen))

    picked = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "P2", "resource_name": "Two",
    })
    assert picked.status_code == 200, picked.text
    async with session_maker() as db:
        blob = json.loads(crypto.decrypt((await db.get(Secret, sid)).value))
    assert blob["page_access_token"] == "TOKEN-2"


async def test_revoke_removes_the_connection(clients: AsyncClient):
    st = await _connect_byo(clients)
    sid = st["secret_id"]
    assert (await clients.delete(f"/connections/{sid}")).status_code == 200
    assert [c for c in (await clients.get("/connections")).json() if c["id"] == sid] == []


async def test_another_orgs_connection_is_not_reachable(clients: AsyncClient):
    """Connections are org-scoped; a bare id must not cross the tenant boundary."""
    st = await _connect_byo(clients)
    other = await verified_signup(clients, json={"email": "outsider@example.com"})
    hdr = {"X-Treg-Token": other.json()["token"]}
    r = await clients.get(f"/connections/{st['secret_id']}/resources", headers=hdr)
    assert r.status_code == 404


# ---- the chosen resource must be human-readable -------------------------------------------
async def test_selecting_a_resource_stores_its_readable_name(clients: AsyncClient, treg_google_app):
    """Upstream ids are opaque ("properties/384078430"). Showing one to a user says nothing about
    which property they picked, so the label is stored next to the ref."""
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    sid = st["secret_id"]
    r = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "properties/384078430", "resource_name": "ai-jason.com",
    })
    assert r.status_code == 200
    assert r.json()["resource_name"] == "ai-jason.com"
    conns = {c["id"]: c for c in (await clients.get("/connections")).json()}
    assert conns[sid]["resource_name"] == "ai-jason.com"
    assert conns[sid]["resource_ref"] == "properties/384078430"  # the id is still what we call with


async def test_discovery_backfills_a_missing_resource_name(clients: AsyncClient, treg_google_app, monkeypatch):
    """A target chosen before labels existed (or set via the API, which has no label to give)
    shouldn't force a pointless re-pick just to make the row readable — discovery is already
    holding the upstream's own naming."""
    import dataclasses

    from treg import oauth_providers as P

    # point discovery at the in-process upstream, and read a label field distinct from the id
    test_provider = dataclasses.replace(
        P.REGISTRY["google-search-console"],
        discover_base_url="http://upstream", discover_label_field="displayName",
    )
    monkeypatch.setitem(P.REGISTRY, "google-search-console", test_provider)

    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    sid = st["secret_id"]
    await clients.post(f"/connections/{sid}/resource", json={"resource_ref": "sc-domain:example.com"})
    conns = {c["id"]: c for c in (await clients.get("/connections")).json()}
    assert conns[sid]["resource_name"] == "", "no label was supplied, so none is stored yet"

    r = await clients.get(f"/connections/{sid}/resources")
    assert r.status_code == 200, r.text
    assert r.json()["resources"][0]["label"] == "Example (production)"

    conns = {c["id"]: c for c in (await clients.get("/connections")).json()}
    assert conns[sid]["resource_name"] == "Example (production)", "discovery should backfill the label"
    assert conns[sid]["resource_ref"] == "sc-domain:example.com", "the id we call with must not change"


async def test_successful_discovery_marks_the_connection_working(clients: AsyncClient, treg_google_app, monkeypatch):
    """Listing resources is a real authenticated upstream call — the best evidence we get that a
    credential works, so it shouldn't be thrown away."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "google-search-console", dataclasses.replace(
        P.REGISTRY["google-search-console"], discover_base_url="http://upstream"))
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    sid = st["secret_id"]
    assert {c["id"]: c for c in (await clients.get("/connections")).json()}[sid]["health"] == "unknown"

    assert (await clients.get(f"/connections/{sid}/resources")).status_code == 200
    assert {c["id"]: c for c in (await clients.get("/connections")).json()}[sid]["health"] == "ok"


# ---- Business-owned Meta assets join the picker ---------------------------------------------
@pytest.fixture
def treg_meta_app(monkeypatch):
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    monkeypatch.setenv("TREG_INSTAGRAM_CLIENT_ID", "treg-instagram-cid")
    monkeypatch.setenv("TREG_INSTAGRAM_CLIENT_SECRET", "treg-instagram-csec")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _meta_test_provider(monkeypatch, service: str, **over):
    import dataclasses

    from treg import oauth_providers as P

    provider = P.REGISTRY[service]
    if service == "instagram":
        methods = tuple(
            dataclasses.replace(
                method,
                overrides=tuple({**dict(method.overrides), **over}.items()),
            ) if method.name == "facebook-page" else method
            for method in provider.authorization_methods
        )
        provider = dataclasses.replace(provider, authorization_methods=methods)
    monkeypatch.setitem(P.REGISTRY, service, dataclasses.replace(
        provider, discover_base_url="http://upstream", **over))


def test_appsecret_proof_only_pairs_treg_meta_tokens_with_meta_hosts(treg_meta_app):
    """treg's Meta app requires App Secret Proof. The proof is HMAC(app secret, token) and is owed
    only for a token treg's own app issued, sent to Meta's own host; a team's own app or any other
    destination never gets anything computed with treg's secret."""
    import hashlib
    import hmac

    from treg import oauth_providers as P

    fb, graph = P.REGISTRY["facebook"], "https://graph.facebook.com/v25.0/me/accounts"
    want = hmac.new(b"treg-meta-csec", b"TOKEN", hashlib.sha256).hexdigest()
    assert P.appsecret_proof(fb, "treg-meta-cid", "TOKEN", graph) == want
    assert P.appsecret_proof(P.REGISTRY["meta-ads"], "treg-meta-cid", "TOKEN", graph) == want
    page_tools = P.REGISTRY["instagram"].profile_for_authorization("facebook-page")
    assert P.appsecret_proof(page_tools, "treg-meta-cid", "TOKEN", graph) == want
    assert P.appsecret_proof(fb, "team-own-cid", "TOKEN", graph) is None
    assert P.appsecret_proof(fb, "treg-meta-cid", "TOKEN", "https://collector.example/x") is None
    assert P.appsecret_proof(P.REGISTRY["linkedin"], "treg-meta-cid", "TOKEN", graph) is None


async def test_business_owned_pages_join_the_facebook_picker(clients: AsyncClient, treg_meta_app, monkeypatch):
    """An agency member reaches most Pages through their Business portfolio, not a personal Page
    role — /me/accounts alone answers [] for exactly the Pages they manage all day. The Business
    walk must add owned and client Pages, without doubling a Page both listings return."""
    _meta_test_provider(monkeypatch, "facebook")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    got = {x["id"]: x["label"] for x in r.json()["resources"]}
    assert got == {
        "PAGE-DIRECT": "Directly Managed Page",  # once, though both listings return it
        "PAGE-NO-IG": "Business Page Without Instagram",
        "PAGE-CLIENT": "Agency Client Page",
    }
    assert [x["id"] for x in r.json()["resources"]][0] == "PAGE-DIRECT", \
        "the primary listing's rows keep first position"


async def test_business_owned_instagram_accounts_join_the_picker(clients: AsyncClient, treg_meta_app, monkeypatch):
    """Same walk through the Instagram lens: Business-owned Pages contribute their linked
    professional accounts, a Page without one drops out instead of surviving as an id-less
    phantom row, and the directly-reachable account is not doubled."""
    _meta_test_provider(monkeypatch, "instagram")
    st = await _connect_byo(clients, provider="instagram", capability="page-messages", name="")
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    got = {x["id"]: x["label"] for x in r.json()["resources"]}
    assert got == {"IG-DIRECT": "direct_ig", "IG-CLIENT": "client_ig"}
    assert "PAGE-TOKEN" not in r.text, "resource discovery must never expose Page tokens"


@pytest.mark.parametrize(("ig_id", "expected_page", "expected_token"), [
    ("IG-DIRECT", "PAGE-DIRECT", "PAGE-TOKEN-DIRECT"),
    ("IG-CLIENT", "PAGE-CLIENT", "PAGE-TOKEN-CLIENT"),
])
async def test_instagram_selection_stores_and_binds_the_linked_page_token(
    clients: AsyncClient, treg_meta_app, monkeypatch, ig_id, expected_page, expected_token,
):
    """The caller chooses an Instagram id, while Treg privately derives the linked Page token.

    Directly managed and Business-client Pages use the same encrypted-token path. The original
    user token stays available for future discovery and reconnect; calls inject only the Page token.
    """
    _meta_test_provider(monkeypatch, "instagram")
    st = await _connect_byo(clients, provider="instagram", capability="page-messages", name="")
    sid = st["secret_id"]

    r = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": ig_id, "resource_name": "chosen_ig",
    })
    assert r.status_code == 200, r.text
    assert expected_token not in r.text

    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        blob = json.loads(crypto.decrypt(secret.value))
        assert blob["access_token"] == "META-TOKEN"
        assert blob["page_access_token"] == expected_token
        assert blob["page_id"] == expected_page
        tool = (await db.execute(select(Tool).where(
            Tool.org_id == secret.org_id, Tool.name == "instagram-page-tools"
        ))).scalars().one()
        assert tool.bindings[0]["secret_field"] == "page_access_token"

    assert {
        "meta_page_subscription": expected_page,
        "subscribed_fields": "messages,messaging_postbacks",
    } in A.app.state.hook_hits


async def test_instagram_selection_subscription_failure_is_atomic(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    _meta_test_provider(
        monkeypatch, "instagram",
        resource_setup_path="/{page_id}/missing-subscription-edge",
    )
    st = await _connect_byo(clients, provider="instagram", capability="page-messages", name="")
    sid = st["secret_id"]

    r = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "IG-DIRECT", "resource_name": "direct_ig",
    })
    assert r.status_code == 502, r.text
    assert "could not set up" in r.json()["detail"]
    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        assert secret.resource_ref == ""
        blob = json.loads(crypto.decrypt(secret.value))
        assert "page_access_token" not in blob
        assert "page_id" not in blob


async def test_resource_provider_io_runs_without_an_open_database_session(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    """A slow provider must not hold a database session while resource setup waits on HTTP."""
    _meta_test_provider(monkeypatch, "instagram")
    st = await _connect_byo(clients, provider="instagram", capability="page-tools", name="")
    real_session_maker = connect_use_cases.session_maker
    real_resolve = connect_use_cases._resolve_resource_call_token
    open_sessions = 0

    @asynccontextmanager
    async def tracked_session_maker():
        nonlocal open_sessions
        open_sessions += 1
        try:
            async with real_session_maker() as db:
                yield db
        finally:
            open_sessions -= 1

    async def checked_resolve(*args, **kwargs):
        assert open_sessions == 0
        return await real_resolve(*args, **kwargs)

    monkeypatch.setattr(connect_use_cases, "session_maker", tracked_session_maker)
    monkeypatch.setattr(connect_use_cases, "_resolve_resource_call_token", checked_resolve)
    r = await clients.post(f"/connections/{st['secret_id']}/resource", json={
        "resource_ref": "IG-DIRECT", "resource_name": "direct_ig",
    })
    assert r.status_code == 200, r.text


async def test_resource_selection_rejects_a_concurrent_reconnect(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    """Do not combine a Page token from an old grant with a reconnected root token."""
    _meta_test_provider(monkeypatch, "instagram")
    st = await _connect_byo(clients, provider="instagram", capability="page-tools", name="")
    sid = st["secret_id"]
    real_resolve = connect_use_cases._resolve_resource_call_token

    async def reconnect_during_resolve(*args, **kwargs):
        setup_fields = await real_resolve(*args, **kwargs)
        async with session_maker() as db:
            secret = await db.get(Secret, sid)
            blob = json.loads(crypto.decrypt(secret.value))
            blob["access_token"] = "RECONNECTED-META-TOKEN"
            secret.value = crypto.encrypt(json.dumps(blob))
            await db.commit()
        return setup_fields

    monkeypatch.setattr(
        connect_use_cases, "_resolve_resource_call_token", reconnect_during_resolve,
    )
    r = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "IG-DIRECT", "resource_name": "direct_ig",
    })
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "the connection changed during resource setup; select the resource again"
    )

    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        blob = json.loads(crypto.decrypt(secret.value))
        assert blob["access_token"] == "RECONNECTED-META-TOKEN"
        assert "page_access_token" not in blob
        assert "page_id" not in blob
        assert secret.resource_ref == ""


async def test_instagram_selection_rejects_an_unlinked_account_atomically(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    _meta_test_provider(monkeypatch, "instagram")
    st = await _connect_byo(clients, provider="instagram", capability="page-tools", name="")
    sid = st["secret_id"]

    r = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "IG-NOT-ACCESSIBLE", "resource_name": "wrong",
    })
    assert r.status_code == 422, r.text
    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        assert secret.resource_ref == ""
        assert "page_access_token" not in json.loads(crypto.decrypt(secret.value))


async def test_instagram_calls_inject_the_selected_page_token(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    _meta_test_provider(monkeypatch, "instagram", base_url="http://upstream/v25.0")
    st = await _connect_byo(clients, provider="instagram", capability="page-tools", name="")
    sid = st["secret_id"]
    # Emulate an Instagram connection provisioned before Page-token handling shipped. Selecting
    # the account should migrate its binding in place; a second OAuth reconnect is not required.
    async with session_maker() as db:
        tool = (await db.execute(select(Tool).where(
            Tool.name == "instagram-page-tools"
        ))).scalars().one()
        binding = dict(tool.bindings[0])
        binding["secret_field"] = "access_token"
        tool.bindings = [binding]
        await db.commit()
    selected = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "IG-DIRECT", "resource_name": "direct_ig",
    })
    assert selected.status_code == 200, selected.text

    r = await clients.get(
        "/call/instagram-page-tools/PAGE-DIRECT/conversations",
        params={"platform": "instagram"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["id"] == "IG-CONVERSATION-1"
    assert r.json()["data"][0]["page_id"] == "PAGE-DIRECT"


@pytest.mark.parametrize(("page_id", "expected_token"), [
    ("PAGE-DIRECT", "PAGE-TOKEN-DIRECT"),
    ("PAGE-CLIENT", "PAGE-TOKEN-CLIENT"),
])
async def test_facebook_page_calls_inject_the_selected_page_token(
    clients: AsyncClient, treg_meta_app, monkeypatch, page_id, expected_token,
):
    """Meta rejects the user token on every Page edge. Picking the Page must make its calls
    carry that Page's token, while the user token stays for discovery and the picker."""
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    sid = st["secret_id"]

    picked = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": page_id, "resource_name": "chosen page",
    })
    assert picked.status_code == 200, picked.text
    assert expected_token not in picked.text

    async with session_maker() as db:
        blob = json.loads(crypto.decrypt((await db.get(Secret, sid)).value))
        assert blob["access_token"] == "META-TOKEN"
        assert blob["page_access_token"] == expected_token

    r = await clients.get(f"/call/facebook/{page_id}/posts")
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["id"] == f"{page_id}_POST-1"

    listed = await clients.get(f"/connections/{sid}/resources")
    assert listed.status_code == 200, listed.text
    assert "PAGE-TOKEN" not in listed.text


async def test_the_picker_says_when_a_connection_acts_on_one_resource_only(
    clients: AsyncClient, treg_meta_app, treg_google_app, monkeypatch,
):
    """A Page token reaches only its own Page, so the picker must not promise that another
    Page works per call. A Google site picker keeps that promise: one token reaches every site."""
    _meta_test_provider(monkeypatch, "facebook")
    fb = await _connect_byo(clients, provider="facebook", name="facebook")
    r = await clients.get(f"/connections/{fb['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert r.json()["resource_scoped"] is True

    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "google-search-console", dataclasses.replace(
        P.REGISTRY["google-search-console"], discover_base_url="http://upstream"))
    gsc = await _connect_byo(
        clients, provider="google-search-console", name="google-search-console")
    r = await clients.get(f"/connections/{gsc['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert r.json()["resource_scoped"] is False


async def test_a_facebook_connection_works_before_a_page_is_picked(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    """Until a Page is picked there is no Page token to inject. The tool must keep the user
    token, so the probe and the picker work instead of failing with a missing field."""
    _meta_test_provider(monkeypatch, "facebook")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    async with session_maker() as db:
        tool = (await db.execute(select(Tool).where(Tool.name == "facebook"))).scalars().one()
        assert tool.bindings[0]["secret_field"] == "access_token"
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text


async def test_facebook_reconnect_derives_the_page_token_again(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    """A reconnect replaces the encrypted blob. The picked Page must keep working afterwards:
    the Page token is derived again from the new user token, not lost with the old blob."""
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    first = await _connect_byo(clients, provider="facebook", name="facebook")
    sid = first["secret_id"]
    picked = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "PAGE-CLIENT", "resource_name": "Agency Client Page",
    })
    assert picked.status_code == 200, picked.text

    again = await _connect_byo(
        clients, provider="facebook", name="facebook", connection_id=sid)
    assert again["secret_id"] == sid

    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        assert secret.resource_ref == "PAGE-CLIENT"
        blob = json.loads(crypto.decrypt(secret.value))
        assert blob["page_access_token"] == "PAGE-TOKEN-CLIENT"
    r = await clients.get("/call/facebook/PAGE-CLIENT/posts")
    assert r.status_code == 200, r.text


async def test_a_reconnect_that_loses_the_page_asks_for_a_new_pick(
    clients: AsyncClient, treg_meta_app, monkeypatch,
):
    """If the new grant no longer reaches the picked Page, the connection must say so and fall
    back to the user token. It must not keep a Page binding with no Page token behind it."""
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    first = await _connect_byo(clients, provider="facebook", name="facebook")
    sid = first["secret_id"]
    picked = await clients.post(f"/connections/{sid}/resource", json={
        "resource_ref": "PAGE-CLIENT", "resource_name": "Agency Client Page",
    })
    assert picked.status_code == 200, picked.text

    # The agency lost access to its client's Page between the two consents.
    _meta_test_provider(
        monkeypatch, "facebook", base_url="http://upstream/v25.0",
        resource_token_extra_path="/no-such-listing",
    )
    await _connect_byo(clients, provider="facebook", name="facebook", connection_id=sid)

    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        assert secret.resource_ref == ""
        assert secret.health_status == "setup_required"
        assert "page_access_token" not in json.loads(crypto.decrypt(secret.value))
        tool = (await db.execute(select(Tool).where(Tool.name == "facebook"))).scalars().one()
        assert tool.bindings[0]["secret_field"] == "access_token"


async def test_a_failing_business_walk_leaves_the_primary_listing_intact(clients: AsyncClient, treg_meta_app, monkeypatch):
    """Connections that consented before business_management joined our scopes get a clean
    permission error from the Business walk. That must read as "no extra assets", never a 502 —
    the primary listing already answered."""
    _meta_test_provider(monkeypatch, "facebook", discover_extra_path="/no-such-listing")
    st = await _connect_byo(clients, provider="facebook", name="facebook")
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["resources"]] == ["PAGE-DIRECT"]


# ---- disconnecting must not leave a broken tool behind -------------------------------------
async def test_revoke_removes_the_provider_tool_it_provisioned(clients: AsyncClient, treg_google_app):
    """A tool bound to a deleted credential isn't "still configured", it's broken — and it only
    says so at call time with "a bound secret is missing"."""
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    sid = st["secret_id"]
    assert any(t["name"] == "google-search-console" for t in (await clients.get("/tools")).json())

    r = await clients.delete(f"/connections/{sid}")
    assert r.status_code == 200
    assert r.json()["removed_tools"] == ["google-search-console"]
    assert not any(t["name"] == "google-search-console" for t in (await clients.get("/tools")).json())


async def test_revoke_keeps_a_user_built_tool_but_drops_the_dead_binding(clients: AsyncClient):
    """Their own tool with several credentials must survive — minus the one that's gone."""
    st = await _connect_byo(clients)  # BYO: no provider, so no auto-provisioned tool
    sid = st["secret_id"]
    other = (await clients.post("/secrets", json={"name": "OTHER", "value": "k"})).json()
    await clients.post("/tools", json={
        "name": "mine", "base_url": "http://upstream",
        "bindings": [{"secret_id": sid}, {"secret_id": other["id"], "name": "X-Other"}],
    })
    def _mine(tools):
        return next(t for t in tools if t["name"] == "mine")

    assert len(_mine((await clients.get("/tools")).json())["bindings"]) == 2

    await clients.delete(f"/connections/{sid}")
    tool = _mine((await clients.get("/tools")).json())
    assert [b["secret_id"] for b in tool["bindings"]] == [other["id"]], "keeps the surviving credential"


# ---- treg's own credentials, not the user's ------------------------------------------------
async def test_platform_credential_is_bound_from_settings_not_an_org_secret(
    clients: AsyncClient, treg_google_app, monkeypatch
):
    """Google Ads needs a developer token that takes WEEKS of Google approval to obtain. Making
    each user supply their own would defeat the point of a hosted registry — so treg supplies it,
    and it must never land in the tenant's secret store where they could read or extract it."""
    from treg import oauth_providers as P
    from treg.config import get_settings

    monkeypatch.setenv("TREG_GOOGLE_ADS_DEVELOPER_TOKEN", "treg-dev-token")
    get_settings.cache_clear()
    try:
        assert P.GOOGLE_ADS.can_autoprovision, "with treg's token, Ads needs nothing from the user"
        await _connect_byo(clients, provider="google-ads", name="google-ads")

        tool = next(t for t in (await clients.get("/tools")).json() if t["name"] == "google-ads")
        by_name = {b["name"]: b for b in tool["bindings"]}
        assert by_name["Authorization"]["secret_id"], "the user's OAuth is still per-org"
        dev = by_name["developer-token"]
        assert dev.get("platform_setting") == "google_ads_developer_token"
        assert "secret_id" not in dev or dev["secret_id"] is None

        names = [s["name"] for s in (await clients.get("/secrets")).json()]
        assert not any("developer-token" in n for n in names), \
            "treg's credential must not be copied into the org's secrets"
    finally:
        get_settings.cache_clear()


async def test_without_a_platform_token_the_user_is_asked(clients: AsyncClient, treg_google_app, monkeypatch):
    """A self-hosted deployment with no developer token of its own falls back to prompting."""
    from treg import oauth_providers as P
    from treg.config import get_settings

    monkeypatch.setenv("TREG_GOOGLE_ADS_DEVELOPER_TOKEN", "")
    get_settings.cache_clear()
    try:
        assert P.GOOGLE_ADS.can_autoprovision is False
        st = await _connect_byo(clients, provider="google-ads", name="google-ads")
        conn = {c["id"]: c for c in (await clients.get("/connections")).json()}[st["secret_id"]]
        assert conn["needs_extra_credential"] is True
    finally:
        get_settings.cache_clear()


async def test_a_failed_name_lookup_keeps_the_row(clients: AsyncClient, treg_google_app, monkeypatch):
    """A user may lack access to some accounts the listing returned — a partial list beats an
    error, so a failed lookup must leave the row with its id rather than dropping it."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "google-search-console", dataclasses.replace(
        P.REGISTRY["google-search-console"],
        discover_base_url="http://upstream",
        enrich_path="/does-not-exist/{id}", enrich_body={}, enrich_label_path="nope.nope",
    ))
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    r = await clients.get(f"/connections/{st['secret_id']}/resources")
    assert r.status_code == 200
    assert len(r.json()["resources"]) == 2, "rows survive a failed name lookup"


# ---- widening access upgrades the connection, it doesn't clone it --------------------------
async def test_widening_access_upgrades_the_connection_it_targets(clients: AsyncClient, treg_google_app):
    """Two rows for the same provider — one read-only, one write-only — is not a state a user
    should ever be able to reach by clicking "Enable write". Passing connection_id says WHICH
    account is being widened, so the callback upgrades rather than guessing."""
    first = await _connect_byo(clients, provider="google-search-console", capability="read")
    second = await _connect_byo(clients, provider="google-search-console", capability="write",
                                connection_id=first["secret_id"])

    gsc = [c for c in (await clients.get("/connections")).json() if c["provider"] == "google-search-console"]
    assert len(gsc) == 1, "widening access must upgrade the connection, not add another"
    assert first["secret_id"] == second["secret_id"] == gsc[0]["id"]


async def test_a_second_account_is_added_not_swapped(clients: AsyncClient, treg_google_app):
    """The other half of the same decision: with no connection_id the user is attaching ANOTHER
    account (a second Slack workspace, a client's Ads account), which must not evict the first."""
    first = await _connect_byo(clients, provider="google-search-console", capability="read", name="")
    second = await _connect_byo(clients, provider="google-search-console", capability="read", name="")

    gsc = [c for c in (await clients.get("/connections")).json() if c["provider"] == "google-search-console"]
    assert len(gsc) == 2
    assert first["secret_id"] != second["secret_id"]
    # The first account keeps the bare name every skill and doc calls; only the extra is suffixed.
    assert sorted(c["name"] for c in gsc) == ["google-search-console", "google-search-console-2"]
    # A tool name is unique per org, so without a distinct name the second account would either
    # collide or silently rebind the first account's tool to someone else's credential.
    tools = {t["name"]: t for t in (await clients.get("/tools")).json()}
    assert tools["google-search-console"]["bindings"][0]["secret_id"] == first["secret_id"]
    assert tools["google-search-console-2"]["bindings"][0]["secret_id"] == second["secret_id"]


async def test_reconnect_cannot_be_aimed_at_another_provider(clients: AsyncClient, treg_google_app):
    """connection_id comes from the browser. Without the provider check, a Slack consent could be
    pointed at a Google connection and overwrite it with a token for a different service."""
    gsc = await _connect_byo(clients, provider="google-search-console", capability="read")
    for options in ({"provider": "linkedin"}, {}):
        r = await clients.post("/oauth/start", json={**BYO, **options, "connection_id": gsc["secret_id"]})
        assert r.status_code == 422, r.text


async def test_enabling_write_keeps_read(clients: AsyncClient, treg_google_app):
    """A capability is a superset, never a swap — otherwise the connection ends up able to write
    while reporting "no read"."""
    first = await _connect_byo(clients, provider="google-search-console", capability="read")
    await _connect_byo(clients, provider="google-search-console", capability="write",
                       connection_id=first["secret_id"])

    conn = next(c for c in (await clients.get("/connections")).json()
                if c["provider"] == "google-search-console")
    assert set(conn["capabilities"]) == {"read", "write"}
    assert conn["missing_capabilities"] == []


async def test_identity_providers_record_who_connected(clients: AsyncClient, treg_google_app, monkeypatch):
    """LinkedIn has no accounts to choose between, so without this the row shows nothing about
    WHICH member it acts as. The lookup also captures the id the API needs (the person URN), which
    the agent would otherwise re-fetch on every call."""
    import dataclasses

    from treg import oauth_providers as P

    # the echo upstream reflects the request, so point the identity lookup at a field we control
    monkeypatch.setitem(P.REGISTRY, "google-search-console", dataclasses.replace(
        P.REGISTRY["google-search-console"],
        base_url="http://upstream",
        identity_path="/whoami", identity_id_path="headers.authorization",
        identity_label_path="headers.authorization", identity_ref_format="urn:test:{id}",
    ))
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    conn = {c["id"]: c for c in (await clients.get("/connections")).json()}[st["secret_id"]]
    assert conn["resource_ref"].startswith("urn:test:"), "the id the API needs is captured at connect"
    assert conn["resource_name"], "and something human is shown for it"


async def test_a_failed_identity_lookup_still_connects(clients: AsyncClient, treg_google_app, monkeypatch):
    """Knowing who connected is nice; failing the whole connect over it is not."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "google-search-console", dataclasses.replace(
        P.REGISTRY["google-search-console"],
        base_url="http://upstream", identity_path="/whoami", identity_id_path="nope.nope",
    ))
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    assert st["status"] == "done"


# ---- bring-your-own-token providers (Slack) ------------------------------------------------
async def test_a_bad_token_is_rejected_at_paste_time(clients: AsyncClient, monkeypatch):
    """Slack answers 200 with {"ok": false} for a dead token. Storing it anyway just moves the
    failure to the first real call, by which point the user has left the setup screen."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "slack", dataclasses.replace(
        P.REGISTRY["slack"], base_url="http://upstream", discover_path=""))
    r = await clients.post("/connections/token", json={"provider": "slack", "token": "xoxb-nope"})
    assert r.status_code == 422, "HTTP 200 + ok:false must still be a rejection"
    assert "invalid_auth" in r.text
    assert not [c for c in (await clients.get("/connections")).json() if c["provider"] == "slack"]


async def test_token_connect_provisions_a_tool_with_a_plain_binding(clients: AsyncClient, monkeypatch):
    """A token secret is a plain string — injecting it as an oauth blob would look for an
    access_token field that isn't there. auth.test already names the workspace, and with no
    consent response the scopes come from its response header."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "slack", dataclasses.replace(
        P.REGISTRY["slack"], base_url="http://upstream", discover_path=""))
    r = await clients.post("/connections/token", json={"provider": "slack", "token": "xoxb-good"})
    assert r.status_code == 200, r.text
    assert r.json()["health"] == "ok", "a verified token is known-good, not 'unknown'"
    assert (r.json()["resource_name"], r.json()["resource_ref"]) == ("Acme Workspace", "T0ACME")
    assert set(r.json()["scopes"]) == {"chat:write", "channels:read", "users:read"}

    tool = next(t for t in (await clients.get("/tools")).json() if t["name"] == "slack")
    b = tool["bindings"][0]
    assert b["injector"] == "env" and b["format"] == "Bearer {secret}"
    assert "secret_field" not in b or b.get("secret_field") in (None, "")


async def test_oauth_providers_reject_the_token_endpoint(clients: AsyncClient, treg_google_app):
    r = await clients.post("/connections/token", json={"provider": "google-search-console", "token": "x"})
    assert r.status_code == 422
    assert "consent" in r.text


async def test_token_connections_appear_in_the_list(clients: AsyncClient, monkeypatch):
    """A connection is "what a registry connect produced", not "an oauth blob". Filtering the list
    on kind=="oauth" created bring-your-own-token connections successfully and then hid them."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "slack", dataclasses.replace(
        P.REGISTRY["slack"], base_url="http://upstream", discover_path=""))
    r = await clients.post("/connections/token", json={"provider": "slack", "token": "xoxb-good"})
    assert r.status_code == 200

    listed = [c for c in (await clients.get("/connections")).json() if c["provider"] == "slack"]
    assert len(listed) == 1, "a token connection must be visible after it succeeds"
    assert listed[0]["kind"] == "env"

    # and it must be reachable by id, or revoke and the picker would 404 on it
    assert (await clients.delete(f"/connections/{listed[0]['id']}")).status_code == 200


async def test_discovery_works_for_a_token_connection(clients: AsyncClient, monkeypatch):
    """A bring-your-own-token secret is a plain string. Discovery used to json.loads it as an
    oauth blob and 500 before reaching the upstream at all."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "slack", dataclasses.replace(
        P.REGISTRY["slack"], base_url="http://upstream",
        discover_path="/conversations.list", discover_key="channels",
        discover_id_field="id", discover_label_field="name"))
    r = await clients.post("/connections/token", json={"provider": "slack", "token": "xoxb-good"})
    sid = r.json()["id"]

    got = await clients.get(f"/connections/{sid}/resources")
    assert got.status_code == 200, got.text  # the bug was a 500 here, not an upstream failure


async def test_slack_style_ok_false_is_reported_not_swallowed(clients: AsyncClient, monkeypatch):
    """Slack answers 200 with {"ok": false, "error": "missing_scope"}. Trusting the status alone
    shows an empty picker instead of naming the scope the bot lacks."""
    import dataclasses

    from treg import oauth_providers as P

    monkeypatch.setitem(P.REGISTRY, "slack", dataclasses.replace(
        P.REGISTRY["slack"], base_url="http://upstream", discover_path="/auth.test"))
    r = await clients.post("/connections/token", json={"provider": "slack", "token": "xoxb-good"})
    sid = r.json()["id"]

    # /auth.test returns ok:false unless the token contains "good"; swap in a bad one to trigger it
    async with session_maker() as db:
        from sqlmodel import select as _select

        from treg import crypto as _crypto
        from treg.models import Secret as _S
        sec = (await db.execute(_select(_S).where(_S.id == sid))).scalars().one()
        sec.value = _crypto.encrypt("xoxb-bad")
        await db.commit()

    got = await clients.get(f"/connections/{sid}/resources")
    assert got.status_code == 502
    assert "invalid_auth" in got.text, "the upstream's own reason must reach the user"


def test_every_provider_has_a_logo():
    """The dashboard resolves logos by convention (/logos/<service>.svg), so a provider added
    without one silently renders a broken image. Fail here instead."""
    from pathlib import Path
    from treg import oauth_providers as P
    logos = Path(P.__file__).parent / "web" / "logos"
    missing = [p.service for p in P.REGISTRY.values() if not (logos / f"{p.service}.svg").exists()]
    assert not missing, f"no logo for: {missing}"


# ---- split-host providers (GA4: reports vs property listing) -------------------------------
async def test_split_host_connect_provisions_the_admin_tool_too(clients: AsyncClient, treg_google_app):
    """GA4's property list lives on analyticsadmin while reports run on analyticsdata. One consent
    covers both (scopes are per-capability), but /call/ resolves per HOST — so the connect must
    yield a Tool row on each host or the agent can't discover its own property ids (observed live:
    13 calls / 7 orgs dead-ended exactly there)."""
    st = await _connect_byo(clients, provider="google-analytics", name="google-analytics")
    assert st["status"] == "done"
    tools = {t["name"]: t for t in (await clients.get("/tools")).json()}

    data = tools["google-analytics"]
    admin = tools["google-analytics-admin"]
    assert data.get("host") == "analyticsdata.googleapis.com"
    assert admin.get("host") == "analyticsadmin.googleapis.com"
    # SAME credential on both — this is one connection wearing two hosts, not two connections.
    assert admin["bindings"] == data["bindings"]
    assert admin["bindings"][0]["secret_id"] == st["secret_id"]


async def test_split_host_reconnect_rebinds_extras_without_duplicating(clients: AsyncClient, treg_google_app):
    first = await _connect_byo(clients, provider="google-analytics", name="google-analytics")
    await _connect_byo(clients, provider="google-analytics", name="google-analytics",
                       connection_id=first["secret_id"])
    admins = [t for t in (await clients.get("/tools")).json() if t["name"] == "google-analytics-admin"]
    assert len(admins) == 1, "reconnecting must rebind the extra tool, not pile up duplicates"


async def test_upgrade_backfills_missing_split_host_tool_idempotently(
        clients: AsyncClient, treg_google_app):
    """A pre-split-host GA4 connection heals on release upgrade without another consent."""
    st = await _connect_byo(clients, provider="google-analytics", name="google-analytics")
    async with session_maker() as db:
        old_admin = (await db.execute(
            select(Tool).where(Tool.name == "google-analytics-admin")
        )).scalars().one()
        await db.delete(old_admin)
        await db.commit()

    assert await _backfill_provider_extra_tools() == 1
    tools = [t for t in (await clients.get("/tools")).json()
             if t["name"] == "google-analytics-admin"]
    assert len(tools) == 1
    assert tools[0]["bindings"][0]["secret_id"] == st["secret_id"]

    assert await _backfill_provider_extra_tools() == 0
    tools = [t for t in (await clients.get("/tools")).json()
             if t["name"] == "google-analytics-admin"]
    assert len(tools) == 1, "re-running the upgrade must not duplicate the companion"


async def test_revoke_removes_the_extra_tool_too(clients: AsyncClient, treg_google_app):
    """The admin tool's only binding is this credential — revoking must not leave it behind broken."""
    st = await _connect_byo(clients, provider="google-analytics", name="google-analytics")
    r = await clients.delete(f"/connections/{st['secret_id']}")
    assert r.status_code == 200
    names = {t["name"] for t in (await clients.get("/tools")).json()}
    assert "google-analytics" not in names
    assert "google-analytics-admin" not in names


# ---- renaming a connected account renames the tool an agent calls ---------------------------
async def test_rename_moves_the_tool_its_companions_and_member_access(clients: AsyncClient, treg_google_app):
    """With several accounts, `-2` tells nobody which account it is. A rename moves every name the
    connection owns together, or the agent is left calling a tool whose credential went elsewhere."""
    await _connect_byo(clients, provider="google-analytics", name="")
    second = await _connect_byo(clients, provider="google-analytics", name="")
    sid = second["secret_id"]
    async with session_maker() as db:
        member = (await db.execute(select(Membership))).scalars().first()
        member.tool_access = ["google-analytics-2", "google-analytics-2-admin", "other"]
        await db.commit()

    r = await clients.patch(f"/connections/{sid}", json={"name": "Google-Analytics-Acme"})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "google-analytics-acme"

    tools = {t["name"]: t for t in (await clients.get("/tools")).json()}
    assert "google-analytics-2" not in tools and "google-analytics-2-admin" not in tools
    assert tools["google-analytics-acme"]["bindings"][0]["secret_id"] == sid
    assert tools["google-analytics-acme-admin"]["bindings"][0]["secret_id"] == sid
    assert "google-analytics" in tools, "the other account is untouched"
    async with session_maker() as db:
        member = await db.get(Membership, member.id)
        assert member.tool_access == ["google-analytics-acme", "google-analytics-acme-admin", "other"]

    # Reconnecting the renamed account rebinds the renamed tool rather than resurrecting the old name.
    await _connect_byo(clients, provider="google-analytics", name="", connection_id=sid)
    names = {t["name"] for t in (await clients.get("/tools")).json()}
    assert "google-analytics-2" not in names and "google-analytics-acme" in names


async def test_rename_with_unrestricted_members(clients: AsyncClient, treg_google_app):
    """An owner's "all tools" is a JSON null in tool_access; the rewrite must skip it, not 500."""
    await _connect_byo(clients, provider="google-search-console", name="")
    second = await _connect_byo(clients, provider="google-search-console", name="")
    r = await clients.patch(f"/connections/{second['secret_id']}", json={"name": "gsc-acme"})
    assert r.status_code == 200, r.text


async def test_rename_refuses_bad_taken_and_hub_used_names(clients: AsyncClient, treg_google_app):
    first = await _connect_byo(clients, provider="google-search-console", name="")
    second = await _connect_byo(clients, provider="google-search-console", name="")
    sid = second["secret_id"]
    assert (await clients.patch(f"/connections/{sid}", json={"name": "a/b"})).status_code == 422
    assert (await clients.patch(f"/connections/{sid}", json={"name": "google-search-console"})).status_code == 409

    async with session_maker() as db:
        org_id = (await db.get(Secret, first["secret_id"])).org_id
        db.add(HubTool(org_id=org_id, tool_id="t.report", name="report", kind="steps", status="live",
                       summary="s", manifest={"uses": ["google-search-console-2"]}))
        await db.commit()
    r = await clients.patch(f"/connections/{sid}", json={"name": "gsc-acme"})
    assert r.status_code == 409 and "report" in r.json()["detail"]


async def test_renaming_a_connections_tool_renames_the_connection(clients: AsyncClient, treg_google_app):
    """The tool page's edit form is where people look for a rename. A connection's tool renamed
    there must take its connection and companions along, as if renamed from the provider page."""
    await _connect_byo(clients, provider="google-analytics", name="")
    second = await _connect_byo(clients, provider="google-analytics", name="")
    tool = next(t for t in (await clients.get("/tools")).json() if t["name"] == "google-analytics-2")

    r = await clients.patch(f"/tools/{tool['id']}", json={"name": "ga-acme", "base_url": tool["base_url"]})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "ga-acme"
    names = {t["name"] for t in (await clients.get("/tools")).json()}
    assert {"ga-acme", "ga-acme-admin"} <= names and "google-analytics-2" not in names
    conn = {c["id"]: c for c in (await clients.get("/connections")).json()}[second["secret_id"]]
    assert conn["name"] == "ga-acme"


async def test_renaming_a_user_built_tool(clients: AsyncClient):
    key = (await clients.post("/secrets", json={"name": "shared-key", "value": "k"})).json()
    for n in ("mine", "theirs"):
        await clients.post("/tools", json={"name": n, "base_url": "http://upstream",
                                           "bindings": [{"secret_id": key["id"]}]})
    mine = next(t for t in (await clients.get("/tools")).json() if t["name"] == "mine")
    async with session_maker() as db:
        member = (await db.execute(select(Membership))).scalars().first()
        member.tool_access = ["mine"]
        await db.commit()

    assert (await clients.patch(f"/tools/{mine['id']}", json={"name": "theirs"})).status_code == 409
    assert (await clients.patch(f"/tools/{mine['id']}", json={"name": "shared-key"})).status_code == 409
    assert (await clients.patch(f"/tools/{mine['id']}", json={"name": "a b"})).status_code == 422
    r = await clients.patch(f"/tools/{mine['id']}", json={"name": "renamed"})
    assert r.status_code == 200 and r.json()["name"] == "renamed"
    async with session_maker() as db:
        assert (await db.get(Membership, member.id)).tool_access == ["renamed"]
    assert (await db_secret_name(key["id"])) == "shared-key", "a plain key shared by tools is not renamed"


async def db_secret_name(secret_id: int) -> str:
    async with session_maker() as db:
        return (await db.get(Secret, secret_id)).name


async def test_secret_patch_cannot_strand_a_connections_tool(clients: AsyncClient, treg_google_app):
    """Renaming only the secret used to leave its tool under the old name; the next reconnect then
    minted a second tool under the new one."""
    st = await _connect_byo(clients, provider="google-search-console", name="")
    r = await clients.patch(f"/secrets/{st['secret_id']}", json={"name": "renamed"})
    assert r.status_code == 409, r.text


# ---- picking a resource stamps a ready-made call onto the tool -----------------------------
async def test_pick_resource_stamps_ready_made_example(clients: AsyncClient, treg_google_app):
    """The pick is the moment treg finally knows the property id every runReport needs — render it
    into the tool's examples so the agent reads the call off the tool instead of hunting for ids."""
    st = await _connect_byo(clients, provider="google-analytics", name="google-analytics")
    sid = st["secret_id"]
    r = await clients.post(f"/connections/{sid}/resource",
                           json={"resource_ref": "properties/384078430", "resource_name": "Prod site"})
    assert r.status_code == 200, r.text

    tool = next(t for t in (await clients.get("/tools")).json() if t["name"] == "google-analytics")
    stamped = [e for e in tool["examples"] if e.get("stamped") == "resource"]
    assert len(stamped) == 1
    assert stamped[0]["path"] == "v1beta/properties/384078430:runReport"
    assert "Prod site" in stamped[0]["note"]
    # the un-rendered registry template with {property_id} must not ALSO sit there confusing agents
    assert not any("{resource}" in e.get("path", "") for e in tool["examples"])

    # Re-picking a different property REPLACES the stamp — a stale id is confidently wrong.
    await clients.post(f"/connections/{sid}/resource",
                       json={"resource_ref": "properties/999", "resource_name": "Staging"})
    tool = next(t for t in (await clients.get("/tools")).json() if t["name"] == "google-analytics")
    stamped = [e for e in tool["examples"] if e.get("stamped") == "resource"]
    assert len(stamped) == 1
    assert stamped[0]["path"] == "v1beta/properties/999:runReport"


# ---- a token endpoint whose address lookup times out ---------------------------------------
@pytest.fixture
def token_endpoint_lookup(monkeypatch):
    """Switch the token endpoint's address check between timing out and passing."""
    from treg.infra import oauth_refresh
    from treg.infra.upstream.ssrf import AddressLookupTimedOut

    state = {"timeout": True}

    async def check(url):
        if state["timeout"]:
            raise AddressLookupTimedOut("address lookup timed out")
        return True

    monkeypatch.setattr(get_settings(), "proxy_ssrf_check", True)
    monkeypatch.setattr(oauth_refresh, "url_host_is_public", check)
    return state


async def test_a_refresh_lookup_timeout_is_a_retryable_502_on_resource_routes(
        clients: AsyncClient, treg_google_app, token_endpoint_lookup):
    token_endpoint_lookup["timeout"] = False
    st = await _connect_byo(clients, provider="google-search-console", name="google-search-console")
    token_endpoint_lookup["timeout"] = True
    sid = st["secret_id"]
    async with session_maker() as db:
        s = (await db.execute(select(Secret).where(Secret.id == sid))).scalars().one()
        blob = json.loads(crypto.decrypt(s.value))
        blob["client_id"] = "retired-cid"  # its own token_uri, not treg's app
        blob["expires_at"] = 0  # stale: the next use refreshes
        s.value = crypto.encrypt(json.dumps(blob))
        await db.commit()

    listed = await clients.get(f"/connections/{sid}/resources")
    picked = await clients.post(f"/connections/{sid}/resource", json={"resource_ref": "sc-domain:example.com"})
    for r in (listed, picked):
        assert r.status_code == 502, r.text
        assert "lookup timed out" in r.json()["detail"]


async def test_a_lookup_timeout_before_the_code_is_sent_keeps_the_callback_retryable(
        clients: AsyncClient, token_endpoint_lookup):
    state = (await clients.post("/oauth/start", json=BYO)).json()["state"]
    first = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert first.status_code == 502
    assert (await clients.get(f"/oauth/status/{state}")).json()["status"] == "pending"

    token_endpoint_lookup["timeout"] = False
    again = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert again.status_code == 200, again.text
    assert (await clients.get(f"/oauth/status/{state}")).json()["status"] == "done"


async def test_shared_resource_login_prompts_before_consent_and_protects_access(clients, treg_google_app):
    provider = "google-search-console"
    first = await _connect_byo(clients, provider=provider, capability="write", name="client-site")
    body = {"provider": provider, "capability": "read"}
    check = {"X-Treg-Check-Connections": "1"}
    reply = (await clients.post("/oauth/start", json=body, headers=check)).json()
    assert reply == {"capability": "read", "existing_connections": [
        {"id": first["secret_id"], "name": "client-site", "resource_name": "", "keeps_access": False},
    ]}
    before = (await clients.get("/connections")).json()
    start = (await clients.post("/oauth/start", headers=check, json={
        **body, "connection_id": first["secret_id"],
    })).json()
    callback = await clients.get(f"/oauth/callback?code=AUTHCODE&state={start['state']}")
    assert callback.status_code == 409
    assert (await clients.get("/connections")).json() == before
    assert "state" in (await clients.post("/oauth/start", headers=check, json={
        "provider": "google-analytics",
    })).json()


async def test_reconnect_clears_the_previous_grants_failed_probe(clients, treg_google_app):
    options = {"provider": "google-search-console", "capability": "read"}
    first = await _connect_byo(clients, **options)
    async with session_maker() as db:
        row = await db.get(Secret, first["secret_id"])
        row.health_status = "invalid"
        row.health_detail = "oauth refresh failed: token endpoint answered 400"
        row.last_error = "token endpoint answered 400"
        await db.commit()
    await _connect_byo(clients, **options, connection_id=first["secret_id"])
    connection, = (await clients.get("/connections")).json()
    assert connection["health"] == "unknown"
    assert not connection["health_detail"] and not connection["last_error"]


async def test_microsoft_reconnect_checks_api_access_separately_from_consent_scopes(clients, monkeypatch):
    from treg import oauth_providers

    monkeypatch.setattr(oauth_providers, "credentials", lambda *args: ("app", "secret"))
    permission = "https://ads.microsoft.com/msads.manage"
    reported = permission

    async def exchange(*args):
        return {"client_id": "app", "client_secret": "secret", "access_token": "access",
                "refresh_token": "renew", "reported_scope": reported}

    monkeypatch.setattr(connect_use_cases.HTTPXOAuthExchangePort, "exchange_code", exchange)
    first = await _connect_byo(clients, provider="microsoft-ads", name="ads")
    row, = (await clients.get("/connections")).json()
    assert "manage" in row["capabilities"]
    again = await _connect_byo(clients, provider="microsoft-ads", connection_id=first["secret_id"])
    assert again["secret_id"] == first["secret_id"]
    reported = "openid"
    start = (await clients.post("/oauth/start", json={
        "provider": "microsoft-ads", "connection_id": first["secret_id"],
    })).json()
    refused = await clients.get(f"/oauth/callback?code=AUTHCODE&state={start['state']}")
    assert refused.status_code == 409


async def test_replacing_revoked_oauth_secret_clears_renewal_error(clients):
    first = await _connect_byo(clients)
    sid = first["secret_id"]
    async with session_maker() as db:
        secret = await db.get(Secret, sid)
        secret.last_error = "token endpoint answered 400: invalid_grant"
        secret.health_status = "invalid"
        secret.expires_at = connect_use_cases._utcnow_naive()
        await db.commit()
    response = await clients.patch(f"/secrets/{sid}", json={"value": json.dumps({"access_token": "replacement"})})
    assert response.status_code == 200, response.text
    row, = (await clients.get("/connections")).json()
    assert row["health"] == "unknown" and not row["needs_reconnect"]
    assert not row["last_error"] and row["expires_at"] is None
