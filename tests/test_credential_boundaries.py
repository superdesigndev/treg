"""Which credentials may act for a person, and the lifetime of a signed team key."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import Depends
from fastapi.routing import APIRoute
from sqlmodel import select

from conftest import statements_seen, verified_identity
from treg import crypto
from treg.api import app
from treg.config import get_settings
from treg.domain.identity import access, api_keys, session
from treg.infra.db import get_session, session_maker
from treg.models import ApiKey, Membership, Org, ToolRequest, User
from tests.test_auth import _legacy_token


PERSON = {
    "POST /auth/revoke-tokens": None,
    "GET /auth/cli-token": None,
    "GET /oauth/grants": None,
    "POST /oauth/grants/{family_id}/team": {"team": "other"},
    "GET /referrals": None,
    "POST /referrals/code": None,
    "POST /onboard/demo": {},
    "POST /onboard/reset": None,
    "POST /images/{kind}": None,
    "GET /images/staging/{key:path}": None,
    "PUT /me/avatar": {"key": None},
    "PUT /orgs/{org_id}/avatar": {"key": None},
    "GET /showcase/my-teams": None,
    "GET /showcase/teams/{org_id}/apps": None,
    "POST /showcase/teams/{org_id}/apps": {},
    "PATCH /showcase/apps/{app_id}": {"fields": {}, "expected_version": 1},
    "DELETE /showcase/apps/{app_id}": None,
    "GET /showcase/teams/{org_id}/keys": None,
    "PUT /showcase/apps/{app_id}/usage": {"source": "team"},
    "POST /showcase/apps/{app_id}/remove": None,
}
ONBOARDING = {"GET /invites/mine": None, "POST /onboard/skip": None}
JOIN = {
    "POST /orgs": {"name": "Other"},
    "POST /onboard/team": {},
    "POST /invites/accept": {"code": "invite"},
    "POST /invites/{invite_id}/accept": None,
}


def test_account_route_dependencies():
    expected = {
        access.require_person: set(PERSON),
        access.require_onboarding: set(ONBOARDING),
        access.require_team_joiner: set(JOIN),
        access.require_identity: {"GET /orgs"},
    }
    found = {dependency: set() for dependency in expected}

    def visit(dep, route):
        if dep.call in found:
            found[dep.call].update(f"{method} {route.path}" for method in route.methods - {"HEAD"})
        for child in dep.dependencies:
            visit(child, route)

    for route in app.routes:
        if isinstance(route, APIRoute):
            visit(route.dependant, route)
    assert found == expected


def _headers(token, org=""):
    return {"X-Treg-Token": token, "X-Treg-Org": org}


async def _assert_forbidden(client, routes, headers, org_id):
    for route, body in routes.items():
        method, path = route.split()
        path = path.replace("{key:path}", "preview").format(
            org_id=org_id, invite_id=1, family_id="sample", kind="user_avatar", app_id=1)
        response = await client.request(method, path, headers=headers, json=body)
        assert response.status_code == 403, (route, response.text)
        assert "set-cookie" not in response.headers
        assert "token" not in response.json()


async def _restricted(client, kind, org_id, uid):
    if kind == "additional":
        return (await client.post(f"/orgs/{org_id}/api-keys", json={"name": "CI"})).json()["secret"]
    if kind == "agent":
        return (await client.post(f"/orgs/{org_id}/agents", json={"name": "worker"})).json()["token"]
    if kind == "legacy":
        token = crypto.new_token()
        async with session_maker() as db:
            membership = (await db.execute(select(Membership).where(
                Membership.user_id == uid, Membership.org_id == org_id))).scalar_one()
            membership.token_hash = crypto.hash_token(token)
            await db.commit()
        return token
    if kind == "bridge":
        return session.make_identity(uid, ttl=120)
    assert kind == "bootstrap"
    return session.make_identity(uid, scope=session.BOOTSTRAP_SCOPE, ttl=600)


@pytest.mark.parametrize("kind", ["additional", "legacy", "agent", "bridge", "bootstrap"])
async def test_account_permissions_and_token_precedence(clients, kind, monkeypatch):
    monkeypatch.setattr(get_settings(), "intercom_secret", "test")
    claims = session.read_identity_claims(clients.headers["X-Treg-Token"])
    uid = claims["uid"]
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    token = await _restricted(clients, kind, org_id, uid)
    other = (await clients.post("/orgs", json={"name": "Elsewhere"})).json()
    headers = _headers(token, claims["org"])
    routes = PERSON | JOIN
    if kind != "bootstrap":
        routes |= ONBOARDING
    await api_keys.drain_last_used()
    with statements_seen() as statements:
        for cookie in (False, True):
            if cookie:
                clients.cookies.set(session.COOKIE, session.make_session(uid))
            await _assert_forbidden(clients, routes, headers, org_id)
            await _assert_forbidden(clients, {"PUT /orgs/{org_id}/avatar": {"key": None}}, headers, other["org_id"])
            assert (await clients.get("/rankings", headers=headers)).status_code == 404
    assert not [s for s in statements if s.startswith(("update ", "insert ", "delete "))]
    async with session_maker() as db:
        assert (await db.get(User, uid)).token_version == claims["tv"]
    me = await clients.get("/auth/me", headers=headers)
    assert me.status_code == 200 and "intercom_user_hash" not in me.json()
    if kind == "bootstrap":
        for route in JOIN:
            method, path = route.replace("{invite_id}", "1").split()
            refused = await clients.request(method, path, json=JOIN[route], headers=headers)
            assert "treg login" in refused.text
        return
    if kind == "agent":
        assert (await clients.get("/orgs", headers=headers)).status_code == 403
    if kind in ("additional", "legacy"):
        foreign = _headers(token, other["org"])
        listed = (await clients.get("/orgs", headers=foreign)).json()
        assert [(o["org_id"], o["active"]) for o in listed] == [(org_id, True)]
        home = (await clients.get("/home", headers=foreign)).json()
        assert home["teams"] == 1 and home["team"] == claims["org"]
    assert (await clients.get("/tools", headers=headers)).status_code == 200


@pytest.mark.parametrize("kind", ["additional", "legacy", "bridge", "agent"])
async def test_default_rotation_and_enable_require_a_person(clients, kind):
    claims = session.read_identity_claims(clients.headers["X-Treg-Token"])
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    keys = f"/orgs/{org_id}/api-keys"
    default = (await clients.get(keys)).json()[0]
    token = await _restricted(clients, kind, org_id, claims["uid"])
    headers = _headers(token, claims["org"])
    clients.cookies.set(session.COOKIE, session.make_session(claims["uid"]))
    path = f"{keys}/{default['id']}"
    for action, state in (("rotate", api_keys.ACTIVE), ("enable", api_keys.DISABLED)):
        if action == "enable":
            assert (await clients.post(path + "/disable")).status_code == 200
        if kind != "agent":
            rows = (await clients.get(keys, headers=headers)).json()
            row = next(row for row in rows if row["id"] == default["id"])
            assert not row["can_rotate"] and not row["can_rotate_disabled"] and not row["can_enable"]
            if kind == "additional" and action == "rotate":
                extra = next(row for row in rows if row["kind"] == api_keys.ADDITIONAL_KIND)
                assert extra["can_rotate"]
                rotated = await clients.post(f"{keys}/{extra['id']}/rotate", headers=headers)
                assert rotated.status_code == 200
                headers = _headers(rotated.json()["secret"], claims["org"])
            if kind == "legacy":
                # Listing keys registers the hash. Also exercise a first use before registration.
                headers = _headers(await _restricted(clients, kind, org_id, claims["uid"]), claims["org"])
        await api_keys.drain_last_used()
        api_keys._last_used_claims.clear()
        with statements_seen() as statements:
            for cookie in (False, True):
                clients.cookies.clear()
                if cookie:
                    clients.cookies.set(session.COOKIE, session.make_session(claims["uid"]))
                for operation in (("enable", "rotate") if action == "enable" else ("rotate",)):
                    response = await clients.post(f"{path}/{operation}", headers=headers)
                    assert response.status_code == 403 and "set-cookie" not in response.headers
            await api_keys.drain_last_used()
        assert not [s for s in statements if s.startswith(("update ", "insert ", "delete "))]
        async with session_maker() as db:
            row = await db.get(ApiKey, default["id"])
            assert row.state == state and row.default_generation == claims["kg"]
    assert (await clients.post(path + "/enable", headers=_headers("", claims["org"]))).status_code == 200


async def _invitation(client, email):
    org_id = (await client.get("/auth/me")).json()["org_id"]
    invite = await client.post(f"/orgs/{org_id}/invites", json={"email": email})
    assert invite.status_code == 200, invite.text
    return invite.json()["code"]


@pytest.mark.parametrize("door", ["create", "onboard", "code", "id"])
async def test_bootstrap_first_team(clients, door):
    email = "first@example.org"
    headers = _headers(await verified_identity(clients, email))
    assert (await clients.get("/orgs", headers=headers)).json() == []
    assert (await clients.get("/home", headers=headers)).json()["team"] is None
    await _assert_forbidden(clients, PERSON, headers, 1)
    code = await _invitation(clients, email)
    invite, = (await clients.get("/invites/mine", headers=headers)).json()
    if door != "onboard":
        assert (await clients.post("/onboard/skip", headers=headers)).status_code == 200
    path, body = {
        "create": ("/orgs", {"name": "First"}),
        "onboard": ("/onboard/team", {}),
        "code": ("/invites/accept", {"code": code}),
        "id": (f"/invites/{invite['id']}/accept", None),
    }[door]
    made = await clients.post(path, headers=headers, json=body)
    assert made.status_code == 200, made.text
    assert (await clients.get("/tools", headers=_headers(made.json()["token"]))).status_code == 200
    assert (await clients.get("/invites/mine", headers=headers)).status_code == 200
    assert (await clients.post("/onboard/skip", headers=headers)).status_code == 200
    await _assert_forbidden(clients, JOIN, headers, invite["org_id"])


async def test_parallel_bootstrap_writes_recheck_membership_after_authentication(clients, monkeypatch):
    email = "parallel@example.org"
    token = await verified_identity(clients, email)
    uid = session.read_identity_claims(token)["uid"]
    headers = _headers(token)
    code = await _invitation(clients, email)
    invite, = (await clients.get("/invites/mine", headers=headers)).json()
    barrier = asyncio.Barrier(4)

    async def together(identity=Depends(access._account), db=Depends(get_session)):
        joiner = await access.require_team_joiner(identity, db)
        assert not db.in_transaction()
        await asyncio.wait_for(barrier.wait(), 10)
        return joiner

    monkeypatch.setitem(app.dependency_overrides, access.require_team_joiner, together)
    results = await asyncio.gather(
        clients.post("/orgs", json={"name": "First"}, headers=headers),
        clients.post("/onboard/team", headers=headers),
        clients.post("/invites/accept", json={"code": code}, headers=headers),
        clients.post(f"/invites/{invite['id']}/accept", headers=headers),
    )
    assert sorted(r.status_code for r in results) == [200, 403, 403, 403]
    async with session_maker() as db:
        membership = (await db.execute(select(Membership).where(Membership.user_id == uid))).scalar_one()
        key = (await db.execute(select(ApiKey).where(ApiKey.membership_id == membership.id))).scalar_one()
        assert key.kind == api_keys.DEFAULT_KIND


def test_claim_shapes():
    assert not session.is_default_key(None)
    for data in ({"scope": "unknown"}, {"scope": session.TEAM_SCOPE},
                 {"scope": session.BOOTSTRAP_SCOPE, "org": "one"},
                 {"scope": session.BOOTSTRAP_SCOPE}, {"key_generation": 1}):
        assert session.read_identity_claims(session.make_identity(1, **data)) is None
    for scope in (session.BOOTSTRAP_SCOPE, None):
        claims = session.read_identity_claims(session.make_identity(1, ttl=120, scope=scope))
        assert not session.is_default_key(claims)
        assert session.is_oauth_bridge(claims) == (scope is None)
    expiring = session.read_identity_claims(session.make_identity(1, org="one", ttl=120))
    assert session.is_default_key(expiring) and not session.is_oauth_bridge(expiring)
    assert session.read_session_claims(_legacy_token(uid=1, org="one", exp=int(time.time()) + 60)) is None


def _variants(token):
    claims = session.read_identity_claims(token)
    return token, _legacy_token(uid=claims["uid"], tv=claims["tv"], org=claims["org"], kg=claims["kg"])


async def _assert_dead(client, tokens, destination="", detail="revoked key"):
    for token in tokens:
        for path in ("/auth/me", "/orgs", "/home", "/auth/cli-token", "/tools"):
            response = await client.get(path, headers=_headers(token, destination))
            assert response.status_code == 401, (path, response.text)
            assert response.json()["detail"] == detail
            assert "set-cookie" not in response.headers


@pytest.mark.parametrize("change", ["remove", "leave", "delete", "rename"])
@pytest.mark.parametrize("disabled", [False, True])
async def test_default_lifetime_follows_the_issuing_membership(clients, change, disabled):
    owner = (await clients.get("/auth/me")).json()
    org_id, slug = owner["org_id"], owner["org"]
    email = "member@example.org"
    bootstrap = await verified_identity(clients, email)
    uid = session.read_identity_claims(bootstrap)["uid"]
    clients.cookies.set(session.COOKIE, session.make_session(uid))
    personal = (await clients.post("/orgs", headers=_headers(bootstrap), json={"name": "Personal"})).json()

    async def join():
        code = await _invitation(clients, email)
        joined = await clients.post("/invites/accept", json={"code": code}, headers=_headers(personal["token"]))
        assert joined.status_code == 200, joined.text
        return joined.json()["token"]

    first = await join()
    assert 1 <= session.read_identity_claims(first)["kg"] < 1 << 30
    keys = f"/orgs/{org_id}/api-keys"
    default, = (await clients.get(keys, headers=_headers(first))).json()
    path = f"{keys}/{default['id']}"
    replacement = (await clients.post(path + "/rotate", headers=_headers(first))).json()["secret"]
    current = _variants(replacement)
    await _assert_dead(clients, _variants(first), personal["org"])
    for token in current:
        assert (await clients.get("/tools", headers=_headers(token))).status_code == 200
        assert (await clients.get("/tools", headers=_headers(token, personal["org"]))).status_code == 403
        exchanged = await clients.get("/auth/cli-token", headers=_headers(token, personal["org"]))
        assert exchanged.json()["token"] == personal["token"]
    if disabled:
        assert (await clients.post(path + "/disable")).status_code == 200
        await _assert_dead(clients, current, personal["org"], "disabled key")

    if change == "remove":
        response = await clients.delete(f"/orgs/{org_id}/members/{uid}")
    elif change == "leave":
        response = await clients.post(f"/orgs/{org_id}/leave", headers=_headers("", slug))
    elif change == "delete":
        response = await clients.delete(f"/orgs/{org_id}", params={"confirm": slug})
    else:
        assert (await clients.patch(f"/orgs/{org_id}", json={"slug": "renamed"})).status_code == 200
        if not disabled:
            for token in current:
                assert (await clients.get("/tools", headers=_headers(token, "renamed"))).status_code == 200
                assert (await clients.get("/auth/me", headers=_headers(token))).json()["org"] == "renamed"
        response = await clients.patch(f"/orgs/{org_id}", json={"slug": "renamed-again"})
    assert response.status_code == 200, response.text
    await _assert_dead(clients, (*_variants(first), *current))
    if change == "rename":
        return
    if change == "delete":
        recreated = await clients.post("/orgs", json={"name": slug}, headers=_headers(personal["token"]))
        assert recreated.json()["org"] == slug
        fresh = recreated.json()["token"]
    else:
        fresh = await join()
    assert (await clients.get("/tools", headers=_headers(fresh))).status_code == 200
    await _assert_dead(clients, current, personal["org"])


async def test_missing_default_never_provisions_itself(clients):
    token = clients.headers["X-Treg-Token"]
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    await api_keys.drain_last_used()
    async with session_maker() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.org_id == org_id))).scalar_one()
        await db.delete(key)
        await db.commit()
    await _assert_dead(clients, _variants(token))
    async with session_maker() as db:
        assert (await db.execute(select(ApiKey).where(ApiKey.org_id == org_id))).first() is None


async def test_numeric_slug_is_never_a_team_id_in_a_signed_claim(clients):
    team = (await clients.get("/auth/me")).json()
    slug = str(team["org_id"])
    numeric = (await clients.post("/orgs", json={"name": slug})).json()
    assert numeric["org"] == slug
    async with session_maker() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.org_id == team["org_id"]))).scalar_one()
        key.default_generation = session.read_identity_claims(numeric["token"])["kg"]
        await db.commit()
    deleted = await clients.delete(f"/orgs/{numeric['org_id']}", params={"confirm": slug},
                                   headers=_headers(numeric["token"]))
    assert deleted.status_code == 200
    await _assert_dead(clients, _variants(numeric["token"]), team["org"])


@pytest.mark.parametrize("protocol", [None, "1"])
async def test_cli_token_reports_disabled_destination_without_signing(clients, monkeypatch, protocol):
    source = clients.headers["X-Treg-Token"]
    claims = session.read_identity_claims(source)
    dest = (await clients.post("/orgs", json={"name": "Destination"})).json()
    keys = f"/orgs/{dest['org_id']}/api-keys"
    default, = (await clients.get(keys, headers=_headers(dest["token"]))).json()
    assert (await clients.post(f"{keys}/{default['id']}/disable", headers=_headers(dest["token"]))).status_code == 200

    clients.cookies.set(session.COOKIE, session.make_session(claims["uid"]))
    monkeypatch.setattr(get_settings(), "public_url", "https://registry.example/")
    monkeypatch.setattr(session, "make_identity", lambda *a, **kw: pytest.fail("signed a disabled key"))
    headers = {"X-Treg-Org": dest["org"]}
    if protocol:
        headers["X-Treg-Key-Protocol"] = protocol
    legacy = _legacy_token(uid=claims["uid"], tv=claims["tv"])
    for token in ("", legacy, source, dest["token"]):
        headers["X-Treg-Token"] = token
        response = await clients.get("/auth/cli-token", headers=headers)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "X-Treg-Key-Protocol"
        data = response.json()
        if token == dest["token"]:
            assert response.status_code == 401 and data["detail"] == "disabled key"
            continue
        assert response.status_code == (409 if protocol else 200)
        if protocol:
            detail = data.pop("detail")
            assert "Default key" in detail and "disabled" in detail and dest["org"] in detail
            assert "https://registry.example/app#orgs/keys" in detail
        assert data == {
            "token": None, "email": default["identity"], "org": dest["org"],
            "default_key_id": default["id"], "default_key_state": "disabled",
        }
    refused = await clients.get("/tools", headers=_headers(legacy, dest["org"]))
    assert refused.status_code == 401 and refused.json()["detail"] == "disabled key"


async def test_generation_zero_compatibility_and_suspension(clients):
    token = clients.headers["X-Treg-Token"]
    claims = session.read_identity_claims(token)
    uid, slug = claims["uid"], claims["org"]
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    old = _legacy_token(uid=uid, org=slug, exp=int(time.time()) + 600)
    clients.cookies.set(session.COOKIE, old)
    assert (await clients.get("/auth/me", headers=_headers(""))).status_code == 401
    await _assert_dead(clients, [old])
    for identity in (session.make_identity(uid), _legacy_token(uid=uid)):
        assert (await clients.get("/tools", headers=_headers(identity, slug))).status_code == 200
        assert (await clients.get("/auth/cli-token", headers=_headers(identity, slug))).json()["token"] == token
    async with session_maker() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.org_id == org_id))).scalar_one()
        key.default_generation = 0
        await db.commit()
    assert (await clients.get("/tools", headers=_headers(old))).status_code == 200
    async with session_maker() as db:
        (await db.get(Org, org_id)).suspended = True
        await db.commit()
    for live in (old, session.make_identity(uid, org=slug, scope=session.TEAM_SCOPE, key_generation=0)):
        assert (await clients.get("/auth/me", headers=_headers(live))).status_code == 200
        response = await clients.get("/tools", headers=_headers(live))
        assert response.status_code == 403 and response.json()["detail"] == "org suspended"


async def test_tool_requests_treat_rotated_and_disabled_keys_as_anonymous(clients):
    token = clients.headers["X-Treg-Token"]
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    keys = f"/orgs/{org_id}/api-keys"
    default, = (await clients.get(keys)).json()
    path = f"{keys}/{default['id']}"
    current = (await clients.post(path + "/rotate")).json()["secret"]
    rotated = await clients.post("/tool-requests", headers=_headers(token), json={"capability": "rotated-key"})
    assert rotated.status_code == 200, rotated.text
    assert (await clients.post(path + "/disable", headers=_headers(current))).status_code == 200
    disabled = await clients.post("/tool-requests", headers=_headers(current), json={"capability": "disabled-key"})
    assert disabled.status_code == 200, disabled.text
    async with session_maker() as db:
        rows = [(r.capability, r.org_id, r.user_email) for r in (await db.execute(select(ToolRequest))).scalars()]
    assert rows == [("rotated-key", None, ""), ("disabled-key", None, "")]
