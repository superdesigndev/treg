"""`treg login --github`: GitHub's device flow, against an in-process fake GitHub."""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Form
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from treg import analytics
from treg.api import app
from treg.config import get_settings
from treg.domain.identity import session as sess
from treg.infra.db import reset_db, session_maker
from treg.models import User


def _github(state: dict) -> FastAPI:
    g = FastAPI()

    @g.post("/login/device/code")
    async def code(client_id: str = Form(...), scope: str = Form("")) -> dict:
        state["client_id"] = client_id
        return {"device_code": "dev-secret", "user_code": "ABCD-1234",
                "verification_uri": "https://evil.example/device", "expires_in": 900, "interval": 5}

    @g.post("/login/oauth/access_token")
    async def token(device_code: str = Form(...), grant_type: str = Form(...)) -> dict:
        assert device_code == "dev-secret"
        assert grant_type == "urn:ietf:params:oauth:grant-type:device_code"
        return state["answers"].pop(0)

    @g.get("/user")
    async def user() -> dict:
        return {"login": "octo", "email": None, "created_at": state["created_at"]}

    @g.get("/user/emails")
    async def emails() -> list:
        return [{"email": "octo@example.com", "primary": True, "verified": True}]

    return g


@pytest.fixture
async def device(monkeypatch):
    for key, value in {
        "TREG_GITHUB_CLIENT_ID": "cid", "TREG_GITHUB_DEVICE_CLIENT_ID": "device-cid",
        "TREG_GITHUB_TOKEN_URL": "http://gh/login/oauth/access_token",
        "TREG_GITHUB_DEVICE_CODE_URL": "http://gh/login/device/code",
        "TREG_GITHUB_API_URL": "http://gh", "TREG_SESSION_SECRET": "test-session-secret",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    await reset_db()
    state = {"answers": [], "created_at": "2020-01-01T00:00:00Z", "events": []}
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: state["events"].append(a))
    app.state.http = AsyncClient(transport=ASGITransport(app=_github(state)), base_url="http://gh")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        yield c, state
    await app.state.http.aclose()
    get_settings.cache_clear()


async def _start(c, source="last30days") -> dict:
    r = await c.post("/auth/github/device/start", json={"source": source})
    assert r.status_code == 200, r.text
    return r.json()


async def test_device_login_signs_in_once_with_source(device):
    c, state = device
    started = await _start(c)
    assert state["client_id"] == "device-cid"
    assert started["user_code"] == "ABCD-1234"
    assert started["verification_uri"] == "https://github.com/login/device"  # never GitHub's echo
    assert "dev-secret" not in str(started)

    state["answers"] = [{"error": "authorization_pending"}, {"error": "slow_down", "interval": 10},
                        {"access_token": "gho_test"}]
    poll = {"login_id": started["login_id"]}
    assert (await c.post("/auth/github/device/poll", json=poll)).json() == {"status": "pending"}
    assert (await c.post("/auth/github/device/poll", json=poll)).json() == {"status": "pending", "interval": 10}
    done = (await c.post("/auth/github/device/poll", json=poll)).json()
    assert done["status"] == "ok" and done["email"] == "octo@example.com"
    assert sess.read_identity_claims(done["token"])["uid"]

    again = await c.post("/auth/github/device/poll", json=poll)  # single use
    assert again.status_code == 400

    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == "octo@example.com"))).scalar_one()
    assert user.signup_promo_available and user.signup_source == "last30days"
    signups = [e for e in state["events"] if e[1] == "signup_completed"]
    assert signups == [("octo@example.com", "signup_completed", {
        "signup_method": "github", "entry_surface": "unknown", "client": "cli_github",
        "captcha": "device", "source": "last30days"})]


async def test_young_github_account_signs_in_without_credit(device):
    c, state = device
    state["created_at"] = "2099-01-01T00:00:00Z"
    started = await _start(c, source="Not A Slug!")
    state["answers"] = [{"access_token": "gho_test"}]
    done = (await c.post("/auth/github/device/poll", json={"login_id": started["login_id"]})).json()
    assert done["status"] == "ok"
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == "octo@example.com"))).scalar_one()
    assert not user.signup_promo_available and user.signup_source == ""
    signup = next(e for e in state["events"] if e[1] == "signup_completed")
    assert "source" not in signup[2]


async def test_a_source_never_changes_an_existing_user(device):
    c, state = device
    async with session_maker() as db:
        db.add(User(email="octo@example.com"))
        await db.commit()
    started = await _start(c)
    state["answers"] = [{"access_token": "gho_test"}]
    assert (await c.post("/auth/github/device/poll", json={"login_id": started["login_id"]})).json()["status"] == "ok"
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == "octo@example.com"))).scalar_one()
    assert user.signup_source == ""


async def test_denied_login_is_forgotten(device):
    c, state = device
    started = await _start(c)
    state["answers"] = [{"error": "access_denied"}]
    poll = {"login_id": started["login_id"]}
    assert (await c.post("/auth/github/device/poll", json=poll)).status_code == 403
    assert (await c.post("/auth/github/device/poll", json=poll)).status_code == 400


async def test_unknown_login_id_is_refused(device):
    c, _ = device
    assert (await c.post("/auth/github/device/poll", json={"login_id": "nope-nope-nope"})).status_code == 400
    assert (await c.post("/auth/github/device/poll", json={"login_id": "<x>"})).status_code == 400


async def test_device_login_stamps_person_email_in_posthog(monkeypatch, posthog_events):
    for key, value in {
        "TREG_GITHUB_CLIENT_ID": "cid", "TREG_GITHUB_DEVICE_CLIENT_ID": "device-cid",
        "TREG_GITHUB_TOKEN_URL": "http://gh/login/oauth/access_token",
        "TREG_GITHUB_DEVICE_CODE_URL": "http://gh/login/device/code",
        "TREG_GITHUB_API_URL": "http://gh", "TREG_SESSION_SECRET": "test-session-secret",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)
    await reset_db()
    state = {"answers": [{"access_token": "gho_test"}], "created_at": "2020-01-01T00:00:00Z"}
    app.state.http = AsyncClient(transport=ASGITransport(app=_github(state)), base_url="http://gh")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            started = await _start(c)
            done = await c.post("/auth/github/device/poll", json={"login_id": started["login_id"]})
            assert done.status_code == 200 and done.json()["status"] == "ok"
    finally:
        await app.state.http.aclose()
        get_settings.cache_clear()

    signups = await posthog_events("signup_completed")
    assert len(signups) == 1
    assert signups[0]["distinct_id"] == "octo@example.com"
    assert signups[0]["properties"]["client"] == "cli_github"
    assert signups[0]["properties"]["$process_person_profile"] is True
    assert signups[0]["properties"]["$geoip_disable"] is True
    assert signups[0]["properties"]["$set"] == {"email": "octo@example.com"}


async def test_an_existing_team_member_gets_the_team_key_through_the_session(device):
    """A bootstrap token cannot mint a team's key; the poll's session cookie can, as email verify's."""
    c, state = device
    state["answers"] = [{"access_token": "gho_test"}]
    first = (await c.post("/auth/github/device/poll", json={"login_id": (await _start(c))["login_id"]})).json()
    made = await c.post("/orgs", json={"name": "Acme"}, headers={"X-Treg-Token": first["token"]})
    assert made.status_code == 200, made.text
    slug = made.json()["org"]

    c.cookies.clear()
    state["answers"] = [{"access_token": "gho_test"}]
    r = await c.post("/auth/github/device/poll", json={"login_id": (await _start(c))["login_id"]})
    assert r.status_code == 200 and "session_cookie" not in r.json()
    assert c.cookies.get(sess.COOKIE)
    key = await c.get("/auth/cli-token", headers={"X-Treg-Org": slug})
    assert key.status_code == 200, key.text
    assert key.json()["org"] == slug and key.json()["token"]
