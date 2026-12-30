"""Google One Tap: a signed-out homepage visitor signs in with the ID token Google hands the page."""
from __future__ import annotations

import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from conftest import reset_db
from treg import analytics
from treg.api import app
from treg.config import get_settings
from treg.domain.identity import session as sess
from treg.infra import google_id_token, turnstile
from treg.infra.db import session_maker
from treg.models import Org, User

EMAIL = "tapper@example.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Google:
    """Google's key endpoint, with the keys it publishes now."""

    def __init__(self):
        self.published = {"k1": KEY}
        self.up = True
        self.reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == google_id_token.KEYS_URL
        self.reads += 1
        if not self.up:
            return httpx.Response(503)
        keys = [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key())), "kid": kid, "alg": "RS256",
                 "use": "sig"} for kid, k in self.published.items()]
        return httpx.Response(200, json={"keys": keys}, headers={"cache-control": "public, max-age=20000"})


@pytest.fixture
async def one_tap(monkeypatch):
    monkeypatch.setenv("TREG_GOOGLE_CLIENT_ID", "gid")
    monkeypatch.setenv("TREG_GOOGLE_ONE_TAP", "true")
    monkeypatch.setenv("TREG_SESSION_SECRET", "test-session-secret")
    get_settings.cache_clear()
    google_id_token.reset()
    await reset_db()
    google = Google()
    app.state.http = AsyncClient(transport=httpx.MockTransport(google))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client, google
    await app.state.http.aclose()
    google_id_token.reset()
    get_settings.cache_clear()


def _token(nonce, *, key=KEY, kid="k1", **changed):
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "aud": "gid", "sub": "1", "iat": now, "exp": now + 3600,
              "nonce": nonce, "email": EMAIL, "email_verified": True, **changed}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


async def _start(client):
    started = await client.post("/auth/google/one-tap/start")
    assert started.status_code == 200 and started.json()["client_id"] == "gid"
    return started.json()["nonce"]


async def _finish(client, token):
    return await client.post("/auth/google/one-tap/callback", data={"credential": token})


async def test_a_new_visitor_is_signed_in_and_counted_as_one_tap(one_tap, monkeypatch):
    client, _ = one_tap
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append(a))
    done = await _finish(client, _token(await _start(client)))
    assert done.status_code == 303 and done.headers["location"] == "/app"
    assert (await client.get("/auth/me")).json()["email"] == EMAIL
    signup = next(e for e in events if e[1] == "signup_completed")
    assert signup[2]["signup_method"] == "google" and signup[2]["client"] == "one_tap"


@pytest.mark.parametrize("changed", [
    {"aud": "someone-else"},
    {"iss": "https://accounts.example.com"},
    {"exp": int(time.time()) - 600},
    {"nonce": "another-browser"},
    {"nonce": None},
    {"email_verified": False},
    {"email_verified": "false"},
    {"email": ""},
    {"key": OTHER_KEY},
    {"kid": "unpublished"},
])
async def test_a_token_not_meant_for_this_browser_signs_nobody_in(one_tap, changed):
    client, _ = one_tap
    refused = await _finish(client, _token(**{"nonce": await _start(client), **changed}))
    assert refused.status_code == 400
    assert client.cookies.get(sess.COOKIE) is None
    async with session_maker() as s:
        assert (await s.execute(select(User))).first() is None


async def test_an_unsigned_token_and_a_missing_cookie_are_refused(one_tap):
    client, _ = one_tap
    nonce = await _start(client)
    unsigned = jwt.encode({"aud": "gid", "iss": "accounts.google.com", "nonce": nonce, "email": EMAIL,
                           "email_verified": True, "sub": "1", "iat": int(time.time()),
                           "exp": int(time.time()) + 60}, None, algorithm="none", headers={"kid": "k1"})
    assert (await _finish(client, unsigned)).status_code == 400
    client.cookies.clear()
    assert (await _finish(client, _token(nonce))).status_code == 400
    assert client.cookies.get(sess.COOKIE) is None


async def test_a_rotated_google_key_is_picked_up_and_junk_keys_do_not_refetch(one_tap, monkeypatch):
    client, google = one_tap
    await _finish(client, _token(await _start(client)))
    google.published = {"k2": OTHER_KEY}
    for _ in range(3):
        assert (await _finish(client, _token(await _start(client), kid="junk"))).status_code == 400
    assert google.reads == 1
    monkeypatch.setattr(google_id_token, "REFETCH_AFTER_S", 0.0)
    assert (await _finish(client, _token(await _start(client), key=OTHER_KEY, kid="k2"))).status_code == 303
    assert google.reads == 2


async def test_google_keys_down_fails_the_sign_in_and_recovers(one_tap):
    client, google = one_tap
    google.up = False
    assert (await _finish(client, _token(await _start(client)))).status_code == 502
    google.up = True
    assert (await _finish(client, _token(await _start(client)))).status_code == 303


@pytest.mark.parametrize("captcha,funded", [("real-token", True), ("", False)])
async def test_a_new_address_earns_credit_only_through_the_browser_check(one_tap, monkeypatch, captcha, funded):
    client, _ = one_tap
    settings = get_settings()
    for name, value in {"turnstile_site_key": "k", "turnstile_secret": "s", "turnstile_mode": "enforce",
                        "turnstile_hostnames": "treg.example"}.items():
        monkeypatch.setattr(settings, name, value)

    async def siteverify(form):
        return {"success": True, "action": "social_start", "hostname": "treg.example"}
    monkeypatch.setattr(turnstile, "siteverify", siteverify)
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append(a))

    waiting = await _finish(client, _token(await _start(client)))
    assert waiting.status_code == 303 and waiting.headers["location"] == "/auth/social/check"
    assert client.cookies.get(sess.COOKIE) is None
    assert (await client.post("/auth/social/check", data={"captcha_token": captcha})).status_code == 302
    team = await client.post("/orgs", json={"name": "tap-team"})
    async with session_maker() as s:
        balance = (await s.get(Org, team.json()["org_id"])).balance_micro
    assert balance == (settings.promo_grant_micro if funded else 0)
    assert next(e for e in events if e[1] == "signup_completed")[2]["client"] == "one_tap"


async def test_only_a_signed_out_homepage_offers_it(one_tap):
    client, _ = one_tap
    for page in ("/", "/?home=v2"):
        out = await client.get(page)
        assert "/media/one-tap.js" in out.text
        assert out.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    await _finish(client, _token(await _start(client)))
    assert "/media/one-tap.js" not in (await client.get("/")).text


async def test_off_offers_nothing_and_accepts_nothing(one_tap, monkeypatch):
    client, _ = one_tap
    nonce = await _start(client)
    monkeypatch.setattr(get_settings(), "google_one_tap", False)
    home = await client.get("/")
    assert "/media/one-tap.js" not in home.text and home.headers["referrer-policy"] == "no-referrer"
    assert (await client.post("/auth/google/one-tap/start")).status_code == 404
    refused = await _finish(client, _token(nonce))
    assert refused.status_code == 404 and client.cookies.get(sess.COOKIE) is None
