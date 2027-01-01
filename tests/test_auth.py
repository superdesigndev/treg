"""Phase 1.5 — GitHub OAuth + cookie sessions, and the dual-auth path (session OR X-Treg-Token).

The GitHub endpoints are faked with an in-process ASGI app mounted as the registry's outbound http
client (ASGITransport routes every absolute URL to it), so the callback exchange runs for real.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from treg import crypto
from treg.domain.identity import api_keys, session as sess
from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker
from treg.models import Membership, Org, User


def _github_app(email: str = "octo@example.com") -> FastAPI:
    g = FastAPI()

    @g.post("/login/oauth/access_token")
    async def token() -> dict:
        return {"access_token": "gho_test", "token_type": "bearer"}

    @g.get("/user")
    async def user() -> dict:
        return {"login": "octo", "email": None, "created_at": "2020-01-01T00:00:00Z"}  # email: force /user/emails

    @g.get("/user/emails")
    async def emails() -> list:
        return [{"email": email, "primary": True, "verified": True}]

    return g


# ---- session signing (pure) ---------------------------------------------------------------
def test_session_sign_roundtrip_tamper_expiry():
    t = sess.make_session(42)
    assert sess.read_session(t) == 42
    assert sess.read_session(t + "x") is None          # tampered signature
    assert sess.read_session("garbage") is None         # malformed
    assert sess.read_session(sess.make_session(1, ttl=-1)) is None  # expired


def _legacy_token(**claims) -> str:
    raw = json.dumps(claims, separators=(",", ":")).encode()
    sig = hmac.new(sess._key(), raw, hashlib.sha256).digest()
    return f"{sess._b64(raw)}.{sess._b64(sig)}"


def test_new_identity_and_session_audiences_never_cross():
    identity = sess.make_identity(9, token_version=3, org="acme")
    assert sess.read_identity_claims(identity) == {
        "uid": 9, "tv": 3, "org": "acme", "aud": sess.IDENTITY_AUDIENCE,
    }
    assert sess.read_session_claims(identity) is None

    live_session = sess.make_session(9)
    expired_session = sess.make_session(9, ttl=-1)
    expired_bridge_identity = sess.make_identity(9, ttl=-1)
    assert sess.read_session_claims(live_session)["aud"] == sess.SESSION_AUDIENCE
    assert sess.read_identity_claims(live_session) is None
    assert sess.read_session_claims(expired_session) is None
    assert sess.read_identity_claims(expired_session) is None
    assert sess.read_identity_claims(expired_bridge_identity) is None
    assert sess.read_identity_claims(identity + "x") is None  # signature covers the audience too


def test_legacy_compatibility_stops_at_the_cryptographic_boundary():
    """An org claim distinguishes old team-pinned copied keys. An org-less token with an ``exp``
    could instead be a browser cookie, so bearer compatibility ends when that timestamp passes."""
    expired = int(time.time()) - 1
    future = int(time.time()) + 60
    pinned = _legacy_token(uid=9, tv=0, exp=expired, org="acme")
    stale_ambiguous = _legacy_token(uid=9, tv=0, exp=expired)
    live_ambiguous = _legacy_token(uid=9, tv=0, exp=future)
    pr_era_identity = _legacy_token(uid=9, tv=0)

    assert sess.read_identity_claims(pinned)["org"] == "acme"
    assert sess.read_identity_claims(stale_ambiguous) is None
    assert sess.read_identity_claims(live_ambiguous)["uid"] == 9
    assert sess.read_identity_claims(pr_era_identity)["uid"] == 9
    assert sess.read_session_claims(pinned) is None
    assert sess.read_session_claims(pr_era_identity) is None


def test_typed_identity_scopes_round_trip_and_bootstrap_expires():
    bootstrap = sess.read_identity_claims(sess.make_identity(
        7, ttl=sess.BOOTSTRAP_TTL_SECONDS, scope=sess.BOOTSTRAP_SCOPE,
    ))
    assert bootstrap is not None
    assert bootstrap["scope"] == sess.BOOTSTRAP_SCOPE and bootstrap["exp"] > int(time.time())
    default = sess.read_identity_claims(sess.make_identity(
        7, org="acme", key_generation=2, scope=sess.TEAM_SCOPE,
    ))
    assert default == {
        "uid": 7, "tv": 0, "org": "acme", "kg": 2,
        "aud": sess.IDENTITY_AUDIENCE, "scope": sess.TEAM_SCOPE,
    }


_OAUTH_ENV = {
    "github": {
        "TREG_GITHUB_CLIENT_ID": "cid",
        "TREG_GITHUB_CLIENT_SECRET": "csec",
        "TREG_GITHUB_TOKEN_URL": "http://gh/login/oauth/access_token",
        "TREG_GITHUB_API_URL": "http://gh",
    },
    "google": {
        "TREG_GOOGLE_CLIENT_ID": "gid",
        "TREG_GOOGLE_CLIENT_SECRET": "gsec",
        "TREG_GOOGLE_TOKEN_URL": "http://gg/token",
        "TREG_GOOGLE_USERINFO_URL": "http://gg/userinfo",
    },
}


@asynccontextmanager
async def _oauth_client(monkeypatch, provider: str):
    for key, value in _OAUTH_ENV[provider].items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("TREG_SESSION_SECRET", "test-session-secret")
    get_settings.cache_clear()
    await reset_db()
    upstream, base_url = (_github_app(), "http://gh") if provider == "github" else (_google_app(), "http://gg")
    app.state.http = AsyncClient(transport=ASGITransport(app=upstream), base_url=base_url)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        yield c
    await app.state.http.aclose()
    get_settings.cache_clear()


@pytest.fixture
async def gc(monkeypatch):
    async with _oauth_client(monkeypatch, "github") as c:
        yield c


@pytest.fixture(params=["github", "google"])
async def login(request, monkeypatch):
    async with _oauth_client(monkeypatch, request.param) as c:
        yield request.param, c


@pytest.fixture
async def social_login(monkeypatch):
    """Past the provider's callback the social check is the same for every provider."""
    async with _oauth_client(monkeypatch, "github") as c:
        yield "github", c


async def test_login_creates_user_session_but_no_auto_org(login):
    provider, c = login
    email = {"github": "octo@example.com", "google": "guser@example.com"}[provider]
    r = await c.get(f"/auth/{provider}", follow_redirects=False)
    assert r.status_code == 302
    authorize_host = {"github": "github.com", "google": "accounts.google.com"}[provider]
    assert urlsplit(r.headers["location"]).hostname == authorize_host
    state = c.cookies.get("treg_oauth_state")
    assert state
    cb = await c.get(f"/auth/{provider}/callback?code=abc&state={state}", follow_redirects=False)
    assert cb.status_code == 302 and cb.headers["location"] == "/app"
    assert c.cookies.get("treg_session")  # session cookie set (secure omitted over http)
    me = await c.get("/auth/me")
    assert me.status_code == 200 and me.json()["email"] == email
    # first login creates the USER ONLY - no throwaway personal org; the user names their first team next
    async with session_maker() as s:
        u = (await s.execute(select(User).where(User.email == email))).scalar_one()
        assert u.email_verified_at is not None
        assert u.signup_promo_available
        n = len((await s.execute(select(Membership).where(Membership.user_id == u.id))).scalars().all())
    assert n == 0


async def test_bad_state_rejected(login):
    provider, c = login
    await c.get(f"/auth/{provider}", follow_redirects=False)
    cb = await c.get(f"/auth/{provider}/callback?code=abc&state=WRONG", follow_redirects=False)
    assert cb.status_code == 400
    assert not c.cookies.get("treg_session")
    assert f'href="/auth/{provider}"' in cb.text


_X_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 27_2_1 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Mobile/24B156 Twitter for iPhone/12.55")
_X_ANDROID = ("Mozilla/5.0 (Linux; Android 17; Pixel 9 Build/CP4A.261205.008.B2; wv) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Version/4.0 Chrome/159.0.8154.107 Mobile Safari/537.36 "
              "TwitterAndroid/12.54.3-prod.01")


def _query(response) -> dict:
    return parse_qs(urlsplit(response.headers["location"]).query)


@pytest.mark.parametrize("user_agent", [_X_IPHONE, _X_ANDROID])
@pytest.mark.parametrize("answer", [{"error": "interaction_required"}, {"code": "from-the-first-trip"}])
async def test_google_login_from_x_finishes_in_the_browser_x_hands_it_to(monkeypatch, user_agent, answer):
    async with _oauth_client(monkeypatch, "google") as system_browser:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry",
                               headers={"User-Agent": user_agent}) as x_browser:
            first = _query(await x_browser.get("/auth/google"))
        assert first["prompt"] == ["none"]

        restarted = await system_browser.get("/auth/google/callback",
                                             params={"state": first["state"][0], **answer})
        assert restarted.status_code == 302
        assert not system_browser.cookies.get("treg_session")
        second = _query(restarted)
        assert second["prompt"] == ["select_account"]

        done = await system_browser.get("/auth/google/callback",
                                        params={"state": second["state"][0], "code": "abc"})
        assert done.status_code == 302 and done.headers["location"] == "/app"
        assert (await system_browser.get("/auth/me")).json()["email"] == "guser@example.com"


async def test_google_login_from_x_returns_to_the_page_it_started_on(monkeypatch):
    page = "/web-arena?run=42&mode=blind"
    async with _oauth_client(monkeypatch, "google") as client:
        first = _query(await client.get("/auth/google", params={"return_to": page},
                                        headers={"User-Agent": _X_IPHONE}))
        client.cookies.clear()
        second = _query(await client.get("/auth/google/callback", params={
            "state": first["state"][0], "error": "interaction_required"}))
        done = await client.get("/auth/google/callback", params={"state": second["state"][0], "code": "abc"})
        assert done.headers["location"] == page


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example/", "/app"])
async def test_a_forged_handoff_cannot_choose_where_the_login_lands(monkeypatch, target):
    async with _oauth_client(monkeypatch, "google") as client:
        second = _query(await client.get("/auth/google/callback", params={"state": f"handoff.{target}"}))
        done = await client.get("/auth/google/callback", params={"state": second["state"][0], "code": "abc"})
        assert done.headers["location"] == "/app"


async def test_google_login_restarts_once_when_the_browser_keeps_no_cookies(monkeypatch):
    async with _oauth_client(monkeypatch, "google") as client:
        first = _query(await client.get("/auth/google", headers={"User-Agent": _X_IPHONE}))
        second = _query(await client.get("/auth/google/callback", params={
            "state": first["state"][0], "error": "interaction_required"}))
        client.cookies.clear()
        stopped = await client.get("/auth/google/callback",
                                   params={"state": second["state"][0], "code": "abc"})
        assert stopped.status_code == 400
        assert 'href="/auth/google"' in stopped.text


async def test_terminal_login_opened_in_x_keeps_its_pairing(monkeypatch):
    async with _oauth_client(monkeypatch, "google") as client:
        started = (await client.post("/auth/cli/start")).json()
        begun = _query(await client.get("/auth/google", params={"cli": started["login_id"]},
                                        headers={"User-Agent": _X_IPHONE}))
        assert begun["prompt"] == ["select_account"]
        done = await client.get("/auth/google/callback", params={"state": begun["state"][0], "code": "abc"})
        assert done.headers["location"] == f"/login?cli={started['login_id']}"


async def test_configured_alias_keeps_social_login_on_its_own_origin(login, monkeypatch):
    provider, client = login
    monkeypatch.setenv("TREG_PUBLIC_HOST_ALIASES", '["alias.example"]')
    get_settings.cache_clear()
    client.base_url = "https://alias.example"
    response = await client.get(f"/auth/{provider}")
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["redirect_uri"] == [f"https://alias.example/auth/{provider}/callback"]
    state = client.cookies.get("treg_oauth_state")
    callback = await client.get(f"/auth/{provider}/callback", params={"code": "abc", "state": state})
    assert callback.status_code == 302 and callback.headers["location"] == "/app"
    assert (await client.get("/auth/me")).status_code == 200


async def test_cli_social_callback_returns_to_picker_without_issuing_token(login):
    provider, client = login
    started = (await client.post("/auth/cli/start")).json()
    await client.get(f"/auth/{provider}", params={"cli": started["login_id"]})
    state = client.cookies.get("treg_oauth_state")
    callback = await client.get(f"/auth/{provider}/callback", params={"code": "abc", "state": state})
    assert callback.status_code == 302
    assert callback.headers["location"] == f"/login?cli={started['login_id']}"
    assert client.cookies.get(sess.COOKIE)
    assert (await client.get("/auth/cli/poll", params={"login_id": started["login_id"]})).json() == {
        "status": "pending",
    }
    assert (await client.post("/auth/cli/approve", json=started)).status_code == 200
    result = (await client.get("/auth/cli/poll", params={"login_id": started["login_id"]})).json()
    assert sess.read_identity_claims(result["token"])["scope"] == sess.BOOTSTRAP_SCOPE


async def test_cli_social_callback_storage_failure_uses_the_browser_error_page(login, monkeypatch, caplog):
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from treg.application import auth

    provider, client = login
    started = (await client.post("/auth/cli/start")).json()
    await client.get(f"/auth/{provider}", params={"cli": started["login_id"]})
    state = client.cookies.get("treg_oauth_state")
    consume = auth._consume_cli_state

    def unavailable():
        raise OperationalError("synthetic", {"state": "private-test-value"}, Exception("storage down"))

    async def fail_consume(state):
        with monkeypatch.context() as patch:
            patch.setattr(auth, "database", SimpleNamespace(session_maker=unavailable))
            return await consume(state)

    monkeypatch.setattr(auth, "_consume_cli_state", fail_consume)
    response = await client.get(f"/auth/{provider}/callback", params={"code": "abc", "state": state})
    assert response.status_code == 502  # the existing callback_failed page/status
    assert response.headers["content-type"].startswith("text/html")
    assert "Login failed" in response.text and "Please try again" in response.text
    assert "private-test-value" not in response.text and "private-test-value" not in caplog.text
    assert not client.cookies.get(sess.COOKIE)
    assert (await client.get("/auth/cli/poll", params={"login_id": started["login_id"]})).json() == {
        "status": "pending",
    }


async def test_no_session_no_token_is_401(gc):
    for headers in ({}, {"X-Treg-Token": "unknown"}, {"Cookie": f"treg_session={sess.make_session(1, ttl=-1)}"}):
        refused = await gc.get("/auth/me", headers=headers)
        assert refused.status_code == 401 and refused.json() == {"detail": "no session"}
    assert (await gc.get("/tools")).status_code == 401


# ---- dual auth: a session acts in an org via X-Treg-Org -----------------------------------
async def _seed(email="dev@x.dev", role="owner", superadmin=False):
    slug = email.split("@")[0] + "-team"  # unique per user
    async with session_maker() as s:
        u = User(email=email, is_superadmin=superadmin)
        s.add(u)
        await s.flush()
        o = Org(name="Team", slug=slug)
        s.add(o)
        await s.flush()
        s.add(Membership(user_id=u.id, org_id=o.id, role=role, token_hash=crypto.hash_token("tok-"+email)))
        await s.commit()
        return u.id, o.id, slug


async def test_session_scopes_by_x_treg_org(gc):
    uid, oid, slug = await _seed()
    gc.cookies.set("treg_session", sess.make_session(uid))
    # no org header → 400 (must choose)
    assert (await gc.get("/tools")).status_code == 400
    # with the org header → 200, scoped to that org
    assert (await gc.get("/tools", headers={"X-Treg-Org": slug})).status_code == 200
    # a member endpoint works by org id too
    assert (await gc.get("/tools", headers={"X-Treg-Org": str(oid)})).status_code == 200
    # /orgs lists the session user's memberships (no org needed)
    orgs = await gc.get("/orgs")
    assert orgs.status_code == 200 and orgs.json()[0]["slug"] == slug


async def test_browser_session_securely_exchanges_for_the_selected_default(gc):
    uid, _, slug = await _seed(email="exchange@x.dev")
    gc.cookies.set("treg_session", sess.make_session(uid))
    minted = await gc.get("/auth/cli-token", headers={"X-Treg-Org": slug})
    assert minted.status_code == 200, minted.text
    token = minted.json()["token"]
    claims = sess.read_identity_claims(token)
    assert claims["scope"] == sess.TEAM_SCOPE and claims["org"] == slug
    assert (await gc.get("/tools", headers={"X-Treg-Token": token})).status_code == 200


async def test_a_superadmin_users_session_and_token_never_reach_admin(gc):
    uid, _, _ = await _seed(email="root@x.dev", superadmin=True)
    gc.cookies.set("treg_session", sess.make_session(uid))
    assert (await gc.get("/admin/stats")).status_code == 401
    assert (await gc.get("/admin/stats", headers={"X-Treg-Token": "tok-root@x.dev"})).status_code == 403


async def test_cli_token_without_a_team_mints_a_restricted_bootstrap(clients):
    """An org-less login token identifies the account for onboarding, not a billing team."""
    r = await clients.get("/auth/cli-token")
    assert r.status_code == 200, r.text
    tok = r.json()["token"]
    claims = sess.read_identity_claims(tok)
    assert tok and r.json().get("email") and claims["scope"] == sess.BOOTSTRAP_SCOPE
    assert claims["exp"] > int(time.time())
    slug = (await clients.get("/orgs")).json()[0]["slug"]
    # Supplying a team header cannot turn this onboarding token into a team credential.
    ok = await clients.get("/tools", headers={"X-Treg-Token": tok, "X-Treg-Org": slug})
    assert ok.status_code == 403 and "temporary login token" in ok.json()["detail"]
    assert "`treg login`" in ok.json()["detail"]
    exchange = await clients.get(
        "/auth/cli-token", headers={"X-Treg-Token": tok, "X-Treg-Org": slug},
    )
    assert exchange.status_code == 403


async def test_cli_token_requires_auth(clients):
    r = await clients.get("/auth/cli-token", headers={"X-Treg-Token": "nope"})
    assert r.status_code == 401


async def test_cli_token_bakes_the_active_org_and_works_as_a_BARE_bearer(clients):
    """The point of this whole change: when the dashboard asks for its API key WITH the active team
    (X-Treg-Org), the returned token pins that team — so it authenticates a call as a BARE bearer,
    no X-Treg-Org header. That is what lets it be pasted into an MCP server's Authorization, where no
    second header can travel, and still resolve to the right team."""
    slug = (await clients.get("/orgs")).json()[0]["slug"]
    r = await clients.get("/auth/cli-token", headers={"X-Treg-Org": slug})
    assert r.status_code == 200 and r.json().get("org") == slug, r.text
    baked = r.json()["token"]
    claims = sess.read_identity_claims(baked)
    assert claims["scope"] == sess.TEAM_SCOPE and "exp" not in claims
    # the baked token works with NO X-Treg-Org — the org rides on the token
    ok = await clients.get("/tools", headers={"X-Treg-Token": baked, "X-Treg-Org": ""})
    assert ok.status_code == 200, ok.text
    mismatch = await clients.get(
        "/tools", headers={"X-Treg-Token": baked, "X-Treg-Org": "another-team"},
    )
    assert mismatch.status_code == 403
    assert mismatch.json()["detail"] == (
        "this key belongs to another team — use this team's Default key; "
        "if you use the treg CLI, run `treg update`, then `treg login`"
    )


async def test_team_key_with_its_own_team_header_reads_the_team_by_slug_once(clients):
    """A team-scoped key that also sends its own team as X-Treg-Org names one team twice; the
    request resolves it with one read of the team row, not one per mention."""
    from sqlalchemy import event

    from treg.infra.db import _engine

    slug = (await clients.get("/orgs")).json()[0]["slug"]
    baked = (await clients.get("/auth/cli-token", headers={"X-Treg-Org": slug})).json()["token"]
    slug_reads = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        flat = " ".join(statement.split())
        if " FROM org WHERE org.slug = " in flat:
            slug_reads.append(flat)

    engine = _engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        ok = await clients.get("/tools", headers={"X-Treg-Token": baked, "X-Treg-Org": slug})
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert ok.status_code == 200, ok.text
    assert len(slug_reads) == 1


async def test_orgs_marks_the_team_pinned_tokens_org_active(gc):
    """GET /orgs must mark active the org baked into a team-pinned identity token — that flag is how
    `treg login --token` lands on the right team. Before this, no org was marked active for such a
    token and the CLI guessed the FIRST membership: for a multi-team user, an arbitrary other team."""
    async with session_maker() as s:
        u = User(email="two-teams@x.dev")
        s.add(u)
        await s.flush()
        first = Org(name="First", slug="first-team")
        second = Org(name="Second", slug="second-team")
        s.add(first)
        s.add(second)
        await s.flush()
        s.add(Membership(user_id=u.id, org_id=first.id, role="owner", token_hash=crypto.hash_token("t1")))
        membership = Membership(user_id=u.id, org_id=second.id, role="owner", token_hash=crypto.hash_token("t2"))
        s.add(membership)
        await s.flush()
        default = await api_keys.ensure_default_key(s, membership, u)
        await s.commit()
        uid = u.id
    pinned = sess.make_identity(uid, org="second-team", key_generation=default.default_generation)
    r = await gc.get("/orgs", headers={"X-Treg-Token": pinned})
    assert r.status_code == 200, r.text
    assert [o["slug"] for o in r.json() if o["active"]] == ["second-team"], r.json()
    # An unscoped key can still select the active entry in the switcher.
    r = await gc.get("/orgs", headers={"X-Treg-Token": pinned, "X-Treg-Org": "first-team"})
    assert [o["slug"] for o in r.json() if o["active"]] == ["first-team"], r.json()


async def test_cli_token_refuses_to_pin_a_team_you_are_not_in(clients):
    """The org claim is only baked when the caller is actually a member — a header naming someone
    else's team yields a plain (unpinned) token, never one that pins a team you cannot reach."""
    r = await clients.get("/auth/cli-token", headers={"X-Treg-Org": "some-other-teams-slug"})
    assert r.status_code == 200 and r.json().get("org") is None, r.text
    # and the short-lived bootstrap cannot access team resources
    plain = r.json()["token"]
    assert sess.read_identity_claims(plain)["scope"] == sess.BOOTSTRAP_SCOPE
    assert (await clients.get("/tools", headers={"X-Treg-Token": plain})).status_code == 403


# ---- Google OAuth (a parallel login door) -------------------------------------------------
def _google_app():
    g = FastAPI()

    @g.post("/token")
    async def token() -> dict:
        return {"access_token": "goog_test", "token_type": "bearer"}

    @g.get("/userinfo")
    async def userinfo() -> dict:
        return {"email": "guser@example.com", "email_verified": True}

    return g


async def test_oauth_callback_carries_arena_acquisition_and_counts_signup_once(gc, monkeypatch):
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append(a))
    gc.cookies.set("treg_entry_surface", "arena")
    for _ in range(2):
        await gc.get("/auth/github", params={"return_to": "/enrich-arena"})
        state = gc.cookies.get("treg_oauth_state")
        r = await gc.get("/auth/github/callback", params={"code": "test", "state": state})
        assert r.status_code == 302 and r.headers["location"] == "/enrich-arena"
    signups = [a for a in events if a[1] == "signup_completed"]
    assert len(signups) == 1
    assert signups[0][2] == {"signup_method": "github", "entry_surface": "arena", "client": "browser"}


async def test_oauth_from_follower_analysis_returns_to_the_scan(gc):
    """The scanner saves its form before sign-in; landing on /app instead would strand that draft."""
    await gc.get("/auth/github", params={"return_to": "/follower-analysis"})
    state = gc.cookies.get("treg_oauth_state")
    r = await gc.get("/auth/github/callback", params={"code": "test", "state": state})
    assert r.status_code == 302 and r.headers["location"] == "/follower-analysis"


async def test_oauth_arena_return_cookie_encrypts_and_restores_query(gc):
    from urllib.parse import urlencode

    target = "/enrich-arena?" + urlencode({
        "run": "saved-run", "team": "sales; Secure\r\nSet-Cookie: injected=1",
    })
    started = await gc.get("/auth/github", params={"return_to": target})
    cookie = gc.cookies.get("treg_arena_return")
    assert cookie != target
    assert crypto.decrypt(cookie) == target
    assert set(gc.cookies.keys()) == {"treg_oauth_state", "treg_arena_return"}
    return_header = next(h for h in started.headers.get_list("set-cookie")
                         if h.startswith("treg_arena_return="))
    assert "HttpOnly" in return_header and "SameSite=lax" in return_header


    state = gc.cookies.get("treg_oauth_state")
    response = await gc.get("/auth/github/callback", params={"code": "test", "state": state})
    assert response.status_code == 302
    assert response.headers["location"] == target
    assert gc.cookies.get("treg_arena_return") is None


def test_arena_return_target_accepts_web_arena_only_on_local_path():
    from treg.routers.auth import _arena_return_target
    assert _arena_return_target("/web-arena") == "/web-arena"
    assert _arena_return_target("https://other.example/web-arena") == ""


# ---- Turnstile on the social doors ---------------------------------------------------------------
_EMAILS = {"github": "octo@example.com", "google": "guser@example.com"}


@pytest.fixture
def social_widget(monkeypatch):
    """Turnstile on, in enforce, with siteverify answering `answer` (a pass for social_start)."""
    from treg.infra import turnstile
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_site_key", "1x00000000000000000000AA")
    monkeypatch.setattr(settings, "turnstile_secret", "test-secret")
    monkeypatch.setattr(settings, "turnstile_hostnames", "treg.example")
    monkeypatch.setattr(settings, "turnstile_mode", "enforce")
    state = {"answer": {"success": True, "action": "social_start", "hostname": "treg.example"}, "forms": []}

    async def siteverify(form):
        state["forms"].append(form)
        return state["answer"]

    monkeypatch.setattr(turnstile, "siteverify", siteverify)
    return state


async def _through_provider(client, provider, **params):
    await client.get(f"/auth/{provider}", params=params)
    state = client.cookies.get("treg_oauth_state")
    return await client.get(f"/auth/{provider}/callback", params={"code": "abc", "state": state})


async def _social_sign_up(client, provider, token, **params):
    """Provider, browser check, team: returns (team balance, the response that signed in)."""
    callback = await _through_provider(client, provider, **params)
    assert callback.status_code == 303 and callback.headers["location"] == "/auth/social/check"
    assert client.cookies.get(sess.COOKIE) is None
    page = await client.get("/auth/social/check")
    assert page.status_code == 200 and "tregCaptcha.token('social_start')" in page.text
    finished = await client.post("/auth/social/check", data={"captcha_token": token})
    assert finished.status_code == 302 and client.cookies.get(sess.COOKIE)
    team = await client.post("/orgs", json={"name": "social-team"})
    assert team.status_code == 200, team.text
    async with session_maker() as s:
        return (await s.get(Org, team.json()["org_id"])).balance_micro, finished


async def test_a_new_social_address_passes_the_check_with_credit(login, social_widget):
    provider, client = login
    balance, finished = await _social_sign_up(client, provider, "real-token")
    assert finished.headers["location"] == "/app"
    assert balance == get_settings().promo_grant_micro > 0
    assert [f["response"] for f in social_widget["forms"]] == ["real-token"]


async def test_oauth_signups_stamp_person_email_in_posthog(login, posthog_events):
    provider, client = login
    r = await _through_provider(client, provider)
    assert r.status_code == 302
    signups = await posthog_events("signup_completed")
    assert len(signups) == 1
    expected = _EMAILS[provider]
    assert signups[0]["distinct_id"] == expected
    props = signups[0]["properties"]
    assert props["signup_method"] == provider
    assert props["$process_person_profile"] is True
    assert props["$geoip_disable"] is True
    assert props["$set"] == {"email": expected}


@pytest.mark.parametrize("token,answer", [
    ("", None),
    ("forged", {"success": False, "error-codes": ["invalid-input-response"]}),
    ("wrong-action", {"success": True, "action": "email_start", "hostname": "treg.example"}),
])
async def test_a_failed_social_check_signs_in_without_credit(social_login, social_widget, token, answer):
    provider, client = social_login
    if answer is not None:
        social_widget["answer"] = answer
    balance, finished = await _social_sign_up(client, provider, token)
    assert finished.headers["location"] == "/app"
    assert balance == 0


async def test_observe_keeps_social_credit_for_a_failed_check(social_login, social_widget, monkeypatch):
    provider, client = social_login
    monkeypatch.setattr(get_settings(), "turnstile_mode", "observe")
    balance, _ = await _social_sign_up(client, provider, "")
    assert balance == get_settings().promo_grant_micro


async def test_social_check_off_signs_a_new_address_in_with_credit(social_login, social_widget, monkeypatch, caplog):
    provider, client = social_login
    monkeypatch.setattr(get_settings(), "turnstile_social", False)
    caplog.set_level("INFO", logger="treg")
    callback = await _through_provider(client, provider)
    assert callback.status_code == 302 and callback.headers["location"] == "/app"
    team = await client.post("/orgs", json={"name": "social-team"})
    async with session_maker() as s:
        assert (await s.get(Org, team.json()["org_id"])).balance_micro == get_settings().promo_grant_micro
    assert social_widget["forms"] == []
    assert any(f"event=social_signup door={provider} captcha=- promo=True" in r.getMessage()
               for r in caplog.records)


async def test_a_verified_user_signs_in_without_the_check(social_login, social_widget):
    provider, client = social_login
    async with session_maker() as s:
        s.add(User(email=_EMAILS[provider], email_verified_at=sess_now()))
        await s.commit()
    callback = await _through_provider(client, provider)
    assert callback.status_code == 302 and callback.headers["location"] == "/app"
    assert client.cookies.get(sess.COOKIE) and social_widget["forms"] == []


@pytest.mark.parametrize("token,funded", [("real-token", True), ("", False)])
async def test_an_unproven_user_gets_credit_only_through_a_passed_check(social_login, social_widget, token, funded):
    provider, client = social_login
    async with session_maker() as s:
        s.add(User(email=_EMAILS[provider]))  # as the invite-code door leaves one
        await s.commit()
    balance, _ = await _social_sign_up(client, provider, token)
    assert balance == (get_settings().promo_grant_micro if funded else 0)


async def test_the_social_check_carries_a_cli_handshake(social_login, social_widget):
    provider, client = social_login
    started = (await client.post("/auth/cli/start")).json()
    _, finished = await _social_sign_up(client, provider, "real-token", cli=started["login_id"])
    assert finished.headers["location"] == f"/login?cli={started['login_id']}"


async def test_the_check_runs_once(social_login, social_widget):
    provider, client = social_login
    await _social_sign_up(client, provider, "real-token")
    back = await client.get("/auth/social/check")
    assert back.status_code == 302 and back.headers["location"] == "/app"
    again = await client.post("/auth/social/check", data={"captcha_token": "real-token"})
    assert again.status_code == 400 and "Sign-in expired" in again.text
    assert len(social_widget["forms"]) == 1


async def test_the_social_rate_window_bounds_siteverify_calls(gc, social_widget, monkeypatch):
    from treg.application import auth
    monkeypatch.setattr(auth, "SOCIAL_CHECK_MAX_PER_IP", 2)
    balances = []
    for n in range(3):
        await app.state.http.aclose()
        app.state.http = AsyncClient(transport=ASGITransport(app=_github_app(f"new{n}@example.com")),
                                     base_url="http://gh")
        gc.cookies.clear()
        balances.append((await _social_sign_up(gc, "github", "real-token"))[0])
    assert len(social_widget["forms"]) == 2
    assert balances == [get_settings().promo_grant_micro] * 2 + [0]


async def test_a_new_social_user_logs_its_check_and_github_account_age(gc, social_widget, caplog):
    caplog.set_level("INFO", logger="treg")
    await _social_sign_up(gc, "github", "real-token")
    await _through_provider(gc, "github")  # a verified user logs nothing
    lines = [r.getMessage() for r in caplog.records if "event=social_signup" in r.getMessage()]
    assert len(lines) == 1
    assert re.fullmatch(r"event=social_signup door=github captcha=pass promo=True account_age_days=\d{4}", lines[0])


def test_age_days_reads_the_provider_timestamp():
    from datetime import datetime, timedelta, timezone
    from treg.application.auth import _age_days
    born = (datetime.now(timezone.utc) - timedelta(days=40, hours=1)).isoformat().replace("+00:00", "Z")
    assert _age_days(born) == "40"
    assert _age_days("") == "-" and _age_days("2026-01-01T00:00:00") == "-"


def sess_now():
    from treg.timeutil import utcnow_naive
    return utcnow_naive()
