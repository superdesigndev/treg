"""Account-wide OAuth revocation through consent, exchange and refresh."""

from __future__ import annotations

from collections import Counter

import pytest
from sqlmodel import select

from test_m365_oauth import SECRET, m365_on  # noqa: F401
from test_mcp import _call_tool, mcp_session
from test_mcp_oauth import _first_call_connected, _grant_full, _pkce, _register, _signed_in
from test_table_oauth import REDIRECT as SHEETS_REDIRECT, sheets_on  # noqa: F401
from treg import audit
from treg.application import auth
from treg.domain.identity import api_keys, mcp_oauth, session
from treg.infra.db import session_maker
from treg.models import CallRecord, OAuthCode, OAuthGrant, OAuthRefresh, User


def _approval(client_id, org_id, redirect_uri="https://client.test/cb"):
    verifier, challenge = _pkce()
    return {"client_id": client_id, "org_id": org_id, "redirect_uri": redirect_uri,
            "code_challenge_method": "S256", "code_challenge": challenge}, verifier


async def _pending(clients, client_id, org_id, redirect_uri="https://client.test/cb"):
    form, verifier = _approval(client_id, org_id, redirect_uri)
    if client_id == mcp_oauth.SHEETS_CLIENT_ID:
        form["scope"] = mcp_oauth.SHEETS_SCOPE
    approved = await clients.post("/oauth/authorize", data=form)
    assert approved.status_code == 302, approved.text
    return {"grant_type": "authorization_code", "client_id": client_id,
            "code": approved.headers["location"].split("code=")[1], "redirect_uri": redirect_uri,
            "code_verifier": verifier}


async def _exchange(clients, form):
    response = await clients.post("/oauth/token", data=form)
    assert response.status_code == 200, response.text
    return response.json()


def _refresh(tokens):
    return {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}


def _invalid_grant(response):
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"


async def _reuse_events():
    await audit.drain()
    async with session_maker() as db:
        return (await db.execute(select(CallRecord.org_id).where(
            CallRecord.tool_name == "oauth.refresh_reuse"))).scalars().all()


async def test_revoke_ends_grants_and_pending_codes_only_for_this_user(clients, sheets_on, m365_on, caplog):
    other, other_client, other_org = await _grant_full(clients, "other@example.test")
    other_code = await _pending(clients, other_client, other_org)
    tokens, client_id, org_id = await _grant_full(clients, "owner@example.test")
    clients.headers.pop("X-Treg-Token")
    uid = session.read_session_claims(clients.cookies[session.COOKIE])["uid"]
    rotated = await _exchange(clients, _refresh(tokens))
    sheets = await _exchange(clients, await _pending(clients, mcp_oauth.SHEETS_CLIENT_ID, 0, SHEETS_REDIRECT))
    microsoft_code = await _pending(clients, mcp_oauth.M365_CLIENT_ID, org_id, mcp_oauth.M365_REDIRECT_URI)
    microsoft = await _exchange(clients, {**microsoft_code, "client_secret": SECRET})
    pending = await _pending(clients, client_id, org_id)
    grants = (await clients.get("/oauth/grants")).json()
    assert len(grants) == 3
    assert await _first_call_connected(clients, org_id)
    async with mcp_session(clients) as mc:
        assert "balance_usd" in await _call_tool(mc, "balance", {}, token=rotated["access_token"])

    revoked = await clients.post("/auth/revoke-tokens")
    assert revoked.status_code == 200, revoked.text
    clients.cookies.clear()
    clients.cookies.update(revoked.cookies)
    assert (await clients.get("/oauth/grants")).json() == []
    assert not await _first_call_connected(clients, org_id)
    async with session_maker() as db:
        rows = (await db.execute(select(OAuthRefresh).where(OAuthRefresh.user_id == uid))).scalars().all()
        assert all(row.retired_at is not None for row in rows)
        assert Counter(row.retired_reason for row in rows) == {mcp_oauth.ACCOUNT_REVOKED_REASON: 3, "rotated": 1}
        assert (await db.execute(select(OAuthCode.code))).scalars().all() == [other_code["code"]]
        for grant in grants:
            assert await db.get(OAuthGrant, grant["grant"]) is not None

    _invalid_grant(await clients.post("/oauth/token", data=pending))
    for pair in (rotated, sheets, tokens):
        for _ in range(2):
            _invalid_grant(await clients.post("/oauth/token", data=_refresh(pair)))
    refused = await clients.post("/oauth/token", data=_refresh(microsoft))
    assert refused.status_code == 401 and refused.json()["error"] == "invalid_client"
    _invalid_grant(await clients.post("/oauth/token", data={**_refresh(microsoft), "client_secret": SECRET}))
    assert await _reuse_events() == []
    assert "refresh token reuse" not in caplog.text

    async with mcp_session(clients) as mc:
        assert "balance_usd" not in await _call_tool(mc, "balance", {}, token=rotated["access_token"])
    assert (await clients.get("/table-account", headers={
        "Cookie": "", "Authorization": f"Bearer {sheets['access_token']}"})).status_code == 401
    await _exchange(clients, _refresh(other))
    await _exchange(clients, other_code)

    fresh = await _exchange(clients, await _pending(clients, client_id, org_id))
    assert await _first_call_connected(clients, org_id)
    async with mcp_session(clients) as mc:
        assert "balance_usd" in await _call_tool(mc, "balance", {}, token=fresh["access_token"])


@pytest.mark.parametrize("signal", ["none", "call", "key"])
async def test_first_call_after_revoking_a_moved_grant(clients, signal):
    _, _, original = await _grant_full(clients, "move@example.test")
    clients.headers.pop("X-Treg-Token")
    team = (await clients.post("/orgs", json={"name": "Destination"})).json()
    org_id = team["org_id"]
    grant = (await clients.get("/oauth/grants")).json()[0]["grant"]
    moved = await clients.post(f"/oauth/grants/{grant}/team", json={"team": team["org"]})
    assert moved.status_code == 200
    assert not await _first_call_connected(clients, original)
    assert await _first_call_connected(clients, org_id)
    if signal == "call":
        audit.record_call(org_id=org_id, user_email="move@example.test", tool_name="example",
                          method="GET", path="/call/example", status_code=404)
        await audit.drain()
    elif signal == "key":
        assert (await clients.get("/auth/me", headers={"X-Treg-Token": team["token"]})).status_code == 200
        await api_keys.drain_last_used()
    assert (await clients.post("/auth/revoke-tokens")).status_code == 200
    assert (await clients.get("/oauth/grants")).json() == []
    assert await _first_call_connected(clients, org_id) is (signal != "none")


@pytest.mark.parametrize("end", ["client", "reuse"])
async def test_only_rotation_reuse_with_a_remaining_successor_is_recorded(clients, end):
    tokens, _, org_id = await _grant_full(clients, "rotation@example.test")
    successor = await _exchange(clients, _refresh(tokens))
    if end == "client":
        assert (await clients.post("/oauth/revoke", data={"token": successor["refresh_token"]})).status_code == 200
    for pair in (tokens, successor, tokens):
        _invalid_grant(await clients.post("/oauth/token", data=_refresh(pair)))
    assert await _reuse_events() == ([org_id] if end == "reuse" else [])


@pytest.mark.parametrize("bad", [{"code_verifier": "wrong"}, {"code_verifier": "é"},
                                 {"redirect_uri": "https://client.test/other"}])
async def test_refused_exchange_still_consumes_the_code(clients, bad):
    _, org_id = await _signed_in(clients)
    form = await _pending(clients, await _register(clients), org_id)
    _invalid_grant(await clients.post("/oauth/token", data={**form, **bad}))
    _invalid_grant(await clients.post("/oauth/token", data=form))


async def test_approval_rechecks_logout_before_issuing_the_code(clients, monkeypatch):
    cookie, org_id = await _signed_in(clients)
    form, _ = _approval(await _register(clients), org_id)
    lock = auth.lock_user

    async def sign_out_before_lock(db, user_id):
        await auth.end_session(cookie)
        await lock(db, user_id)

    monkeypatch.setattr(auth, "lock_user", sign_out_before_lock)
    assert (await clients.post("/oauth/authorize", data=form)).status_code == 401
    async with session_maker() as db:
        assert not (await db.execute(select(OAuthCode.id))).first()


async def test_failed_issuance_rolls_back_the_code_and_grant_together(clients, monkeypatch):
    _, org_id = await _signed_in(clients)
    form = await _pending(clients, await _register(clients), org_id)
    issue = auth.issue_refresh

    async def fail_after_issuance(**kwargs):
        await issue(**kwargs)
        await kwargs["db"].flush()
        raise RuntimeError("issuance failed")

    monkeypatch.setattr(auth, "issue_refresh", fail_after_issuance)
    with pytest.raises(RuntimeError, match="issuance failed"):
        await auth.exchange_oauth_token(**form, resource="", refresh_token="")
    async with session_maker() as db:
        assert (await db.execute(select(OAuthCode.code))).scalar_one() == form["code"]
        assert not (await db.execute(select(OAuthGrant.family_id))).first()
        assert not (await db.execute(select(OAuthRefresh.id))).first()


async def test_failed_grant_retirement_rolls_back_the_version_and_codes(clients, monkeypatch):
    tokens, client_id, org_id = await _grant_full(clients, "rollback@example.test")
    pending = await _pending(clients, client_id, org_id)
    claims = session.read_session_claims(clients.cookies[session.COOKIE])
    revoke = mcp_oauth.revoke_user_grants

    async def fail_after_retirement(user_id, db):
        await revoke(user_id, db)
        await db.flush()
        raise RuntimeError("retirement failed")

    monkeypatch.setattr(mcp_oauth, "revoke_user_grants", fail_after_retirement)
    with pytest.raises(RuntimeError, match="retirement failed"):
        await auth.revoke_identity_tokens(claims["uid"])
    async with session_maker() as db:
        assert (await db.get(User, claims["uid"])).token_version == claims["tv"]
    await _exchange(clients, _refresh(tokens))
    await _exchange(clients, pending)
