"""The universal /login page + /auth/cli/approve — `treg login` opens /login?cli=<id>, which
reuses an existing dashboard session (one click) or offers every configured door. Approve is a
POST with a same-origin check so a phished GET link can't complete a handshake by itself.
"""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from treg import crypto
from treg.domain.identity import session as sess
from treg.api import app
from treg.application.auth import CLI_APPROVE_MAX_TRIES, CLI_LOGIN_NS
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker
from treg.models import ApiKey, ApiKeyEvent, Ephemeral, Membership, Org, Tool, User

LID = "abcDEF123-_x"  # a valid login_id shape (only for page-render tests; approve needs a started one)


async def _start(web) -> tuple[str, str]:
    """Begin a login the way the CLI does: the SERVER mints the login_id + pairing code."""
    d = (await web.post("/auth/cli/start")).json()
    return d["login_id"], d["code"]


@pytest.fixture
async def web(monkeypatch):
    """An anonymous browser-shaped client. GitHub configured, Google not — so the page's
    door-rendering is assertable both ways."""
    monkeypatch.setenv("TREG_GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("TREG_GITHUB_CLIENT_SECRET", "csec")
    monkeypatch.setenv("TREG_GOOGLE_CLIENT_ID", "")  # explicit: a dev's .env may configure Google
    monkeypatch.setenv("TREG_SESSION_SECRET", "test-session-secret")
    get_settings.cache_clear()
    await reset_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        yield c
    get_settings.cache_clear()


async def _seed_user(email="pat@x.dev") -> int:
    async with session_maker() as s:
        u = User(email=email)
        s.add(u)
        await s.commit()
        await s.refresh(u)
        return u.id


async def _seed_user_org(email="pat@x.dev", team="Acme", slug="acme", tools=0, suspended=False):
    """A user with a membership in one team (+ optional tool count) — for the /login org picker."""
    async with session_maker() as s:
        u = User(email=email); s.add(u); await s.flush()
        o = Org(name=team, slug=slug, suspended=suspended); s.add(o); await s.flush()
        s.add(Membership(user_id=u.id, org_id=o.id, role="owner", token_hash=crypto.hash_token("t-"+slug)))
        for i in range(tools):
            s.add(Tool(org_id=o.id, name=f"{slug}-tool-{i}", owner=email, base_url="https://api.x.dev",
                       host="api.x.dev", bindings=[]))
        await s.commit()
        return u.id, o


# ---- the page ------------------------------------------------------------------------------
async def test_landing_offers_dashboard_for_a_live_session(web):
    """Members can revisit the homepage without signing out."""
    r = await web.get("/", follow_redirects=False)
    assert r.status_code == 200  # anonymous → marketing landing
    assert 'data-signed-in="false"' in r.text
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    r = await web.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert 'data-signed-in="true"' in r.text
    assert r.headers['cache-control'] == 'private, no-store'
    assert r.headers['vary'] == 'Cookie'
    web.cookies.set("treg_session", sess.make_session(uid, ttl=-1))  # expired session → landing again
    r = await web.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert 'data-signed-in="false"' in r.text


async def test_login_without_cli_redirects_to_dashboard(web):
    r = await web.get("/login", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/app"


async def test_login_rejects_malformed_login_id(web):
    r = await web.get("/login?cli=<script>alert(1)</script>")
    assert r.status_code == 400
    r = await web.get("/login?cli=ab")  # too short
    assert r.status_code == 400


# ---- the org picker: /auth/cli/orgs + approve with a chosen team ---------------------------
async def test_cli_orgs_lists_the_users_teams(web):
    uid, _ = await _seed_user_org(team="Acme", slug="acme", tools=3)
    web.cookies.set("treg_session", sess.make_session(uid))
    d = (await web.get("/auth/cli/orgs")).json()
    assert d["email"] == "pat@x.dev"
    assert d["orgs"] and d["orgs"][0]["slug"] == "acme" and d["orgs"][0]["tool_count"] == 3
    # no session → empty (drives the JS to just show the doors)
    web.cookies.clear()
    anon = (await web.get("/auth/cli/orgs")).json()
    assert anon == {"email": None, "orgs": []}


async def test_cli_orgs_sorts_team_before_personal(web):
    """The personal org (named after the email) sorts last, the team with tools first — so the CLI
    lands on the real team, not the empty personal space."""
    uid, _ = await _seed_user_org(email="dev@x.dev", team="dev@x.dev", slug="dev-personal", tools=0)
    async with session_maker() as s:
        o = Org(name="Superdesign", slug="superdesign"); s.add(o); await s.flush()
        s.add(Membership(user_id=uid, org_id=o.id, role="member", token_hash=crypto.hash_token("t2")))
        s.add(Tool(org_id=o.id, name="stripe", owner="dev@x.dev", base_url="https://api.stripe.com",
                   host="api.stripe.com", bindings=[]))
        await s.commit()
    web.cookies.set("treg_session", sess.make_session(uid))
    orgs = (await web.get("/auth/cli/orgs")).json()["orgs"]
    assert [o["slug"] for o in orgs] == ["superdesign", "dev-personal"]
    assert orgs[0]["personal"] is False and orgs[1]["personal"] is True


async def test_picker_keeps_suspended_teams_after_every_active_team(web):
    uid, _ = await _seed_user_org(tools=3, suspended=True)
    web.cookies.set("treg_session", sess.make_session(uid))

    async def choices():
        orgs = (await web.get("/auth/cli/orgs")).json()["orgs"]
        return [(o["slug"], o["suspended"]) for o in orgs]

    async def add_team(slug, name, suspended):
        async with session_maker() as db:
            org = Org(name=name, slug=slug, suspended=suspended)
            db.add(org)
            await db.flush()
            db.add(Membership(user_id=uid, org_id=org.id, role="member", token_hash=""))
            await db.commit()

    assert await choices() == [("acme", True)]
    await add_team("alpha", "Alpha", True)
    assert await choices() == [("acme", True), ("alpha", True)]
    await add_team("personal", "pat@x.dev", False)
    await add_team("beta", "Beta", False)
    assert await choices() == [("beta", False), ("personal", False), ("acme", True), ("alpha", True)]


async def test_approve_with_org_scopes_the_handshake(web):
    uid, org = await _seed_user_org(team="Acme", slug="acme")
    web.cookies.set("treg_session", sess.make_session(uid))
    lid, code = await _start(web)
    r = await web.post("/auth/cli/approve", json={"login_id": lid, "org": "acme", "code": code})
    assert r.status_code == 200 and r.json()["active_org"] == "acme"
    d = (await web.get(f"/auth/cli/poll?login_id={lid}")).json()  # poll carries no code
    assert d["active_org"] == "acme" and d["token"]  # the CLI adopts the chosen team, no guessing
    claims = sess.read_identity_claims(d["token"])
    assert claims["scope"] == sess.TEAM_SCOPE and claims["org"] == "acme"
    assert "exp" not in claims


async def test_suspended_team_leaves_the_code_pending_for_another_team(web):
    uid, org = await _seed_user_org(suspended=True)
    web.cookies.set("treg_session", sess.make_session(uid))
    assert (await web.post("/orgs", json={"name": "Beta"})).status_code == 200
    lid, code = await _start(web)
    body = {"login_id": lid, "org": org.slug, "code": code}
    poll = f"/auth/cli/poll?login_id={lid}"

    async def pending():
        async with session_maker() as db:
            entry = await db.get(Ephemeral, (CLI_LOGIN_NS, crypto.hash_token(lid)))
            return entry.v, entry.expires_at

    wrong = await web.post("/auth/cli/approve", json={**body, "code": code + "X"})
    assert wrong.status_code == 400 and "doesn't match" in wrong.json()["detail"]
    before = await pending()
    assert before[0]["attempts"] == CLI_APPROVE_MAX_TRIES - 1
    with patch("treg.domain.identity.api_keys.ensure_default_key") as ensure:
        refused = await web.post("/auth/cli/approve", json=body)
        ensure.assert_not_called()
    assert refused.status_code == 403 and refused.headers["cache-control"] == "no-store"
    assert refused.json() == {"detail": "this team is suspended - pick another team"}
    assert await pending() == before
    assert (await web.get(poll)).json() == {"status": "pending"}
    approved = await web.post("/auth/cli/approve", json={**body, "org": "beta"})
    assert approved.status_code == 200
    result = (await web.get(poll)).json()
    assert result["active_org"] == "beta" and sess.read_identity_claims(result["token"])["org"] == "beta"


async def test_cli_token_refuses_a_suspended_team_before_issuing_a_key(web):
    uid, org = await _seed_user_org()
    web.cookies.set("treg_session", sess.make_session(uid))
    headers = {"X-Treg-Org": org.slug}
    token = (await web.get("/auth/cli-token", headers=headers)).json()["token"]
    async with session_maker() as db:
        (await db.get(Org, org.id)).suspended = True
        await db.commit()

    bearer = {"X-Treg-Token": token}
    assert (await web.get("/auth/me", headers=bearer)).status_code == 200
    with patch("treg.domain.identity.api_keys.ensure_default_key") as ensure, patch.object(sess, "make_identity") as mint:
        for auth in ({}, bearer):
            refused = await web.get("/auth/cli-token", headers={**headers, **auth})
            assert refused.status_code == 403 and refused.headers["cache-control"] == "no-store"
            assert refused.json() == {"detail": "org suspended"}
        ensure.assert_not_called()
        mint.assert_not_called()


@pytest.mark.parametrize("retry_team", ["acme", "beta"])
async def test_disabled_default_leaves_the_same_code_usable_after_enabling_or_switching(web, retry_team):
    uid, org = await _seed_user_org()
    web.cookies.set("treg_session", sess.make_session(uid))
    headers = {"X-Treg-Org": org.slug}
    key_id = (await web.get("/auth/cli-token", headers=headers)).json()["default_key_id"]
    path = f"/orgs/{org.id}/api-keys/{key_id}"
    assert (await web.post(f"{path}/disable", headers=headers)).status_code == 200
    assert (await web.post("/orgs", json={"name": "Beta"})).status_code == 200

    lid, code = await _start(web)
    body = {"login_id": lid, "org": org.slug, "code": code}
    wrong = await web.post("/auth/cli/approve", json={**body, "code": code + "X"})
    assert wrong.status_code == 400 and "doesn't match" in wrong.json()["detail"]

    async def snapshot():
        async with session_maker() as db:
            pending = await db.get(Ephemeral, (CLI_LOGIN_NS, crypto.hash_token(lid)))
            events = (await db.execute(select(ApiKeyEvent).order_by(ApiKeyEvent.id))).scalars()
            return pending.v, (await db.get(ApiKey, key_id)).state, [e.model_dump() for e in events]

    before = await snapshot()
    assert before[1] == "disabled" and before[2]
    refused = await web.post("/auth/cli/approve", json=body)
    assert refused.status_code == 409 and refused.headers["cache-control"] == "no-store"
    assert "Default key for this team is disabled" in refused.json()["detail"]
    assert "Team > API Keys" in refused.json()["detail"]
    assert await snapshot() == before
    poll = f"/auth/cli/poll?login_id={lid}"
    assert (await web.get(poll)).json() == {"status": "pending"}

    if retry_team == org.slug:
        assert (await web.post(f"{path}/enable", headers=headers)).status_code == 200
    approved = await web.post("/auth/cli/approve", json={**body, "org": retry_team})
    assert approved.status_code == 200
    result = (await web.get(poll)).json()
    assert result["active_org"] == retry_team
    assert (await web.get("/auth/me", headers={"X-Treg-Token": result["token"]})).json()["org"] == retry_team
    assert (await web.get(poll)).json() == {"status": "pending"}


async def test_approve_rejects_a_foreign_org(web):
    uid, _ = await _seed_user_org(team="Acme", slug="acme")
    async with session_maker() as s:  # a team the user is NOT a member of
        s.add(Org(name="Other", slug="other")); await s.commit()
    web.cookies.set("treg_session", sess.make_session(uid))
    lid, code = await _start(web)
    r = await web.post("/auth/cli/approve", json={"login_id": lid, "org": "other", "code": code})
    assert r.status_code == 403


# ---- approve: completing the handshake from a session --------------------------------------
async def test_approve_completes_the_cli_handshake(web):
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    lid, code = await _start(web)
    r = await web.post("/auth/cli/approve", json={"login_id": lid, "code": code})
    assert r.status_code == 200 and r.json()["email"] == "pat@x.dev"
    # the CLI's (codeless) poll now yields a working identity token, exactly once
    d = (await web.get(f"/auth/cli/poll?login_id={lid}")).json()
    assert d["email"] == "pat@x.dev" and d["token"]
    claims = sess.read_identity_claims(d["token"])
    assert claims["scope"] == sess.BOOTSTRAP_SCOPE and claims["exp"] > int(time.time())
    me = await web.get("/auth/me", headers={"X-Treg-Token": d["token"]})  # token path wins over the cookie
    assert me.status_code == 200 and me.json()["email"] == "pat@x.dev"
    again = (await web.get(f"/auth/cli/poll?login_id={lid}")).json()
    assert again == {"status": "pending"}  # single-use


async def test_approve_requires_a_session(web):
    r = await web.post("/auth/cli/approve", json={"login_id": LID})
    assert r.status_code == 401


async def test_approve_accepts_same_host_origin(web):
    """A browser on localhost sends Origin=<the host it's on>, which is NOT the configured
    public_url — approve must accept the request's own host, not just public_url (regression:
    the first cut compared Origin to public_url only and broke every localhost login)."""
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    lid, code = await _start(web)
    r = await web.post("/auth/cli/approve", json={"login_id": lid, "code": code},
                       headers={"Origin": "http://registry"})  # matches the test client's Host
    assert r.status_code == 200


async def test_approve_rejects_cross_origin(web):
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    r = await web.post("/auth/cli/approve", json={"login_id": LID},
                       headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


async def test_approve_rejects_bad_login_id(web):
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    r = await web.post("/auth/cli/approve", json={"login_id": "no"})
    assert r.status_code == 400


# ---- the email door end-to-end: start → verify → approve → poll -----------------------------
async def test_email_door_completes_the_handshake(web, monkeypatch):
    sent = []

    async def capture_otp(email, code, **kwargs):
        sent.append(code)

    monkeypatch.setattr("treg.email.send_otp", capture_otp)
    start = await web.post("/auth/email/start", json={"email": "new@x.dev"})
    code = start.json().get("dev_code") or sent[0]  # Postgres deliberately never exposes dev codes.
    verify = await web.post("/auth/email/verify", json={"email": "new@x.dev", "code": code})
    assert verify.status_code == 200 and web.cookies.get("treg_session")  # verify set the session
    lid, code = await _start(web)
    r = await web.post("/auth/cli/approve", json={"login_id": lid, "code": code})
    assert r.status_code == 200
    d = (await web.get(f"/auth/cli/poll?login_id={lid}")).json()
    assert d["email"] == "new@x.dev" and d["token"]


async def test_start_mints_a_login_id_and_code(web):
    d = (await web.post("/auth/cli/start")).json()
    assert len(d["login_id"]) >= 8 and len(d["code"]) == 4  # server issues both; the code is short


async def test_login_page_asks_for_the_typed_code_and_ignores_the_link(web):
    """The pairing code only proves anything if the user types it from their own terminal; a code an
    older CLI still appends to the link (#code=...) must never fill it in."""
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    r = await web.get(f"/login?cli={LID}")
    assert r.status_code == 200
    assert 'id="paircode"' in r.text
    assert "location.hash" not in r.text


async def test_login_page_links_to_the_disabled_teams_keys_on_conflict(web):
    page = (await web.get(f"/login?cli={LID}")).text
    assert "e.status=r.status" in page and "e.status===409" in page
    assert "a.href='/app#orgs/keys'" in page and "a.textContent='Open API Keys ↗'" in page
    assert "a.target='_blank'" in page and "a.rel='noopener'" in page
    assert "a.onclick=()=>{if(org)try{localStorage.setItem('treg-active',org)}catch" in page
    assert "document.getElementById('err').append(' ',a)" in page


async def test_approve_requires_a_started_login_and_matching_code(web):
    """The phishing block, enforced at approve: a login not begun via /start can't complete, and a
    wrong/blank code is refused — so a mailed /login?cli=<attacker_id> the victim never started (or
    whose code they don't have) never yields a token. A codeless poll of it returns pending."""
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))

    # a login_id that was never started (what an attacker's mailed link may carry) → refused, no token
    bogus = await web.post("/auth/cli/approve", json={"login_id": LID, "code": "7F3K"})
    assert bogus.status_code == 400
    assert (await web.get(f"/auth/cli/poll?login_id={LID}")).json() == {"status": "pending"}

    lid, code = await _start(web)
    assert (await web.post("/auth/cli/approve", json={"login_id": lid})).status_code == 400          # no code
    assert (await web.post("/auth/cli/approve", json={"login_id": lid, "code": "XXXX"})).status_code == 400  # wrong
    assert (await web.get(f"/auth/cli/poll?login_id={lid}")).json() == {"status": "pending"}          # still nothing
    ok = await web.post("/auth/cli/approve", json={"login_id": lid, "code": code.lower()})  # case-insensitive
    assert ok.status_code == 200
    assert (await web.get(f"/auth/cli/poll?login_id={lid}")).json()["token"]  # the real approver is served


async def test_wrong_code_attempts_are_capped(web):
    """Brute-forcing the short code is bounded: after CLI_APPROVE_MAX_TRIES misses the pending login is
    discarded, so the real code can no longer be ground down (and the correct code then also fails)."""
    uid = await _seed_user()
    web.cookies.set("treg_session", sess.make_session(uid))
    lid, code = await _start(web)
    for _ in range(CLI_APPROVE_MAX_TRIES):
        assert (await web.post("/auth/cli/approve", json={"login_id": lid, "code": "0000"})).status_code == 400
    after = await web.post("/auth/cli/approve", json={"login_id": lid, "code": code})  # even the RIGHT code
    assert after.status_code == 400  # the pending login was discarded after too many misses
