"""Code-free invites: an invite attaches to an email, and proving that email (any login method)
reveals it via /invites/mine and lets you accept it by id — no code required. The code path
(POST /invites/accept) stays as the out-of-band shortcut.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.infra.db import reset_db
from conftest import email_code


@pytest.fixture
async def client():
    await reset_db()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry",
        headers={"ngrok-skip-browser-warning": "1", "X-Treg-Key-Protocol": "1"},
    ) as c:
        yield c


async def _otp(c: AsyncClient, email: str) -> str:
    code = await email_code(c, email)
    return (await c.post("/auth/email/verify", json={"email": email, "code": code})).json()["token"]


def _h(tok: str, org: str | None = None) -> dict:
    h = {"X-Treg-Token": tok}
    if org:
        h["X-Treg-Org"] = org
    return h


async def _make_org_with_invite(c: AsyncClient, owner_email: str, invitee: str, role: str = "member"):
    tok = await _otp(c, owner_email)
    # a fresh user has NO org — creating their first team needs only the identity token (no X-Treg-Org)
    org = (await c.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    await c.post(f"/orgs/{org['org_id']}/invites", json={"email": invitee, "role": role}, headers=_h(org["token"]))
    return org["token"], org


async def test_invite_seen_and_accepted_without_code(client):
    _, org = await _make_org_with_invite(client, "tom@sd.io", "bob@x.io", "member")
    bob = await _otp(client, "bob@x.io")

    mine = (await client.get("/invites/mine", headers=_h(bob))).json()
    assert [(m["org"], m["role"]) for m in mine] == [(org["org"], "member")]

    r = await client.post(f"/invites/{mine[0]['id']}/accept", headers=_h(bob))
    assert r.status_code == 200 and r.json()["role"] == "member"

    assert (await client.get("/invites/mine", headers=_h(bob))).json() == []  # consumed
    slugs = {o["slug"] for o in (await client.get("/orgs", headers=_h(bob))).json()}
    assert org["org"] in slugs  # bob is now a member


async def test_cannot_accept_someone_elses_invite(client):
    tom, org = await _make_org_with_invite(client, "tom@sd.io", "bob@x.io", "member")
    invs = (await client.get(f"/orgs/{org['org_id']}/invites", headers=_h(tom, org["org"]))).json()
    invite_id = invs[0]["id"]

    mallory = await _otp(client, "mallory@evil.io")
    r = await client.post(f"/invites/{invite_id}/accept", headers=_h(mallory))
    assert r.status_code == 403  # the invite is for a different email
    assert (await client.get("/invites/mine", headers=_h(mallory))).json() == []  # sees nothing


async def _invite_code(c: AsyncClient, owner_email: str, invitee: str, role: str = "member") -> str:
    tok = await _otp(c, owner_email)
    org = (await c.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    r = await c.post(f"/orgs/{org['org_id']}/invites",
                     json={"email": invitee, "role": role}, headers=_h(org["token"]))
    return r.json()["code"]


async def test_invite_signin_link_never_mints_a_session(client):
    """A forwarded/leaked invite link must NOT log anyone in. /auth/invite-signin only prefills the
    email on the login page; the invitee still has to prove the email through a real door (OTP)."""
    code = await _invite_code(client, "tom@sd.io", "bob@x.io", "member")

    # A brand-new visitor (own clean cookie jar — the shared `client` holds tom's owner session) opens
    # the invite link. It must bounce to login with the email prefilled and set NO session cookie.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as visitor:
        r = await visitor.get(f"/auth/invite-signin?code={code}", follow_redirects=False)
        assert r.status_code == 303
        assert "invite=bob%40x.io" in r.headers["location"]  # → login, email prefilled
        assert "treg_session" not in r.headers.get("set-cookie", "")  # but NOT logged in
        # The link created no session, so this visitor stays anonymous on an identity-gated route.
        assert (await visitor.get("/invites/mine")).status_code == 401


async def test_invite_signin_link_bad_code_lands_on_site(client):
    r = await client.get("/auth/invite-signin?code=nope", follow_redirects=False)
    assert r.status_code == 303 and "invite_expired=1" in r.headers["location"]
    assert "treg_session" not in r.headers.get("set-cookie", "")


# ---- the emailed link's SECOND secret (email_token): prefills the login, never a session ----

@pytest.fixture
def sent_invites(monkeypatch):
    """Capture what send_invite is called with — the only place the email_token ever surfaces
    (it's deliberately absent from the create-invite response), exactly like a real inbox."""
    from treg import email as email_mod
    sent = []

    async def _capture(email, inviter, org_name, role, code, email_token, expires_at="", link_base="",
                       shared=""):
        sent.append({"email": email, "code": code, "email_token": email_token, "shared": shared,
                     "link_base": link_base})
        return True

    monkeypatch.setattr(email_mod, "send_invite", _capture)
    return sent


async def _fresh(c=None):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://registry")


async def test_email_token_not_in_create_response_and_differs_from_code(client, sent_invites):
    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    r = (await client.post(f"/orgs/{org['org_id']}/invites",
                           json={"email": "bob@x.io", "role": "member"}, headers=_h(org["token"]))).json()
    assert "email_token" not in r  # the admin must never see the inbox-only secret
    assert len(sent_invites) == 1
    assert sent_invites[0]["email_token"] and sent_invites[0]["email_token"] != r["code"]


async def test_email_link_ignores_a_forged_host_header(client, sent_invites, monkeypatch):
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "public_host_aliases", ("alias.example",))
    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    for host in ("attacker.example", "alias.example"):
        r = await client.post(f"/orgs/{org['org_id']}/invites", json={"email": "bob@x.io", "role": "member"},
                              headers={**_h(org["token"]), "host": host})
        assert r.status_code == 200
    public = get_settings().public_url.rstrip("/")
    assert [s["link_base"] for s in sent_invites] == [public, "https://alias.example"]


async def test_email_link_get_prefills_login_and_never_mints_a_session(client, sent_invites):
    await _make_org_with_invite(client, "tom@sd.io", "bob@x.io", "member")
    t = sent_invites[0]["email_token"]
    async with await _fresh() as visitor:
        r = await visitor.get(f"/auth/invite-signin?t={t}", follow_redirects=False)
        assert r.status_code == 303 and "invite=bob%40x.io" in r.headers["location"]
        assert "treg_session" not in r.headers.get("set-cookie", "")
        assert (await visitor.get("/invites/mine")).status_code == 401
        r2 = await visitor.get(f"/auth/invite-signin?t={t}", follow_redirects=False)
        assert r2.status_code == 303 and "invite=bob%40x.io" in r2.headers["location"]


async def test_email_link_post_never_signs_in_an_existing_or_new_user(client, sent_invites):
    await _otp(client, "bob@x.io")  # an existing account must not be reachable through its inbox link
    await _make_org_with_invite(client, "tom@sd.io", "bob@x.io", "member")
    await _make_org_with_invite(client, "ann@sd.io", "new@x.io", "member")
    for sent in sent_invites:
        async with await _fresh() as visitor:
            r = await visitor.post("/auth/invite-signin", content=f"t={sent['email_token']}",
                                   headers={"content-type": "application/x-www-form-urlencoded"},
                                   follow_redirects=False)
            assert r.status_code == 303 and "invite=" in r.headers["location"]
            assert "treg_session" not in r.headers.get("set-cookie", "")
            assert (await visitor.get("/invites/mine")).status_code == 401


async def test_email_link_dies_with_the_invite(client, sent_invites):
    """Revoking the invite kills its emailed link too — both secrets hang off the same row."""
    tom, org = await _make_org_with_invite(client, "tom@sd.io", "bob@x.io", "member")
    invs = (await client.get(f"/orgs/{org['org_id']}/invites", headers=_h(tom, org["org"]))).json()
    await client.delete(f"/orgs/{org['org_id']}/invites/{invs[0]['id']}", headers=_h(tom, org["org"]))
    t = sent_invites[0]["email_token"]
    async with await _fresh() as visitor:
        r = await visitor.get(f"/auth/invite-signin?t={t}", follow_redirects=False)
        assert r.status_code == 303 and "invite_expired=1" in r.headers["location"]


@pytest.mark.parametrize("same_timestamp", [False, True])
async def test_invites_mine_newest_first_with_created_at(client, sent_invites, same_timestamp):
    """Two teams invite the same email → /invites/mine lists the newest invite first (the one whose
    link was most likely just clicked) and carries created_at for the dashboard's sort."""
    _, org1 = await _make_org_with_invite(client, "tom@sd.io", "bob@x.io", "member")
    tok2 = await _otp(client, "ann@other.io")
    org2 = (await client.post("/orgs", json={"name": "Second Team"}, headers=_h(tok2))).json()
    await client.post(f"/orgs/{org2['org_id']}/invites",
                      json={"email": "bob@x.io", "role": "viewer"}, headers=_h(org2["token"]))
    # Control the ordering evidence rather than relying on wall-clock progression. Equal
    # timestamps also occur on coarse clocks and need a stable newest-inserted tiebreaker.
    from datetime import datetime, timedelta
    from sqlmodel import select
    from treg.infra.db import session_maker
    from treg.models import Invite

    async with session_maker() as db:
        invites = (await db.execute(select(Invite).order_by(Invite.id))).scalars().all()
        for index, invite in enumerate(invites):
            invite.created_at = datetime(2026, 1, 1) + timedelta(seconds=0 if same_timestamp else index)
        await db.commit()
    bob = await _otp(client, "bob@x.io")
    mine = (await client.get("/invites/mine", headers=_h(bob))).json()
    assert [m["org"] for m in mine] == [org2["org"], org1["org"]]  # newest first
    assert all(m.get("created_at") for m in mine)


# ---- share-born invites: landing on the shared detail page (Phase 3 of the share flow) ----

SHARE_SKILL = {
    "name": "intercom",
    "recipe": "# intercom\n",
    "secrets": [{"local_name": "key", "kind": "env", "value": "K"}],
    "tools": [{"name": "intercom", "base_url": "http://upstream",
               "bindings": [{"secret": "key", "injector": "env", "location": "header",
                             "name": "Authorization", "format": "Bearer {secret}"}]}],
}


async def test_share_invite_landing_roundtrip_and_redirect(client, sent_invites):
    """An invite created with a landing page: surfaces in /invites/mine, scopes tool access,
    and flavours the email."""
    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    await client.post("/skills", json=SHARE_SKILL, headers=_h(org["token"]))
    r = await client.post(
        f"/orgs/{org['org_id']}/invites",
        json={"email": "bob@x.io", "role": "viewer", "landing": "/app/skills/intercom",
              "tool_access": ["intercom"], "local_run_enabled": False},
        headers=_h(org["token"]))
    assert r.status_code == 200, r.text
    assert "the skill" in sent_invites[0]["shared"] and "intercom" in sent_invites[0]["shared"]

    bob = await _otp(client, "bob@x.io")
    mine = (await client.get("/invites/mine", headers=_h(bob))).json()
    assert mine[0]["landing"] == "/app/skills/intercom"



async def test_share_invite_landing_is_allowlisted(client):
    """landing is a path-only allowlist — an emailed invite link must never become an open redirect."""
    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    for bad in ("https://evil.com", "//evil.com/x", "/app/skills/../../etc", "/app/other/x",
                "/app/skills/", "/app/skills/a/b", "javascript:alert(1)"):
        r = await client.post(f"/orgs/{org['org_id']}/invites",
                              json={"email": "bob@x.io", "landing": bad}, headers=_h(org["token"]))
        assert r.status_code == 422, f"{bad!r} should be rejected, got {r.status_code}"
    ok = await client.post(f"/orgs/{org['org_id']}/invites",
                           json={"email": "bob@x.io", "landing": "/app/tools/stripe-cli"},
                           headers=_h(org["token"]))
    assert ok.status_code == 200


async def test_an_invite_email_is_sent_holding_no_db_connection(client, monkeypatch,
                                                               connections_held_here):
    from treg import email as email_mod
    seen: list[int] = []

    async def _send(*args, **kwargs):
        seen.append(connections_held_here())
        return True

    monkeypatch.setattr(email_mod, "send_invite", _send)
    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    r = await client.post(f"/orgs/{org['org_id']}/invites",
                          json={"email": "bob@x.io", "role": "member"}, headers=_h(org["token"]))
    assert r.status_code == 200, r.text
    assert seen == [0]


# ---- the daily limit: 20 invites per team and per inviting account ----

async def _invite(c, org, email):
    return await c.post(f"/orgs/{org['org_id']}/invites", json={"email": email, "role": "member"},
                        headers=_h(org["token"]))


async def test_a_team_sends_at_most_20_invites_a_day(client, sent_invites, monkeypatch):
    import time
    from types import SimpleNamespace
    from treg import ratestore

    owner = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(owner))).json()
    admin = await _otp(client, "ada@x.io")
    code = (await client.post(f"/orgs/{org['org_id']}/invites", headers=_h(org["token"]),
                              json={"email": "ada@x.io", "role": "admin"})).json()["code"]
    joined = await client.post("/invites/accept", json={"code": code, "email": "ada@x.io"}, headers=_h(admin))
    assert joined.status_code == 200, joined.text

    # Re-inviting one address keeps a single pending invite but sends an email each time.
    for _ in range(19):
        assert (await _invite(client, org, "bob@x.io")).status_code == 200
    refused = await _invite(client, org, "bob@x.io")
    assert refused.status_code == 429, refused.text
    assert "20 invites" in refused.json()["detail"]
    by_admin = await _invite(client, {**org, "token": joined.json()["token"]}, "eve@x.io")
    assert by_admin.status_code == 429, by_admin.text
    assert len(sent_invites) == 20

    # The refusal leaves the earlier invite usable and adds none.
    pending = (await client.get(f"/orgs/{org['org_id']}/invites", headers=_h(org["token"]))).json()
    assert [i["email"] for i in pending] == ["bob@x.io"]
    bob = await _otp(client, "bob@x.io")
    accepted = await client.post("/invites/accept", headers=_h(bob),
                                 json={"code": sent_invites[-1]["code"], "email": "bob@x.io"})
    assert accepted.status_code == 200, accepted.text

    monkeypatch.setattr(ratestore, "time", SimpleNamespace(time=lambda: time.time() + 86401))
    assert (await _invite(client, org, "eve@x.io")).status_code == 200


async def test_an_account_shares_its_daily_invites_across_its_teams(client, sent_invites):
    tok = await _otp(client, "tom@sd.io")
    first, second = [(await client.post("/orgs", json={"name": n}, headers=_h(tok))).json()
                     for n in ("First", "Second")]
    for i in range(20):
        assert (await _invite(client, first if i % 2 else second, f"p{i}@x.io")).status_code == 200
    for org in (first, second):
        assert (await _invite(client, org, "late@x.io")).status_code == 429
    assert len(sent_invites) == 20

    other = await _otp(client, "ann@sd.io")
    third = (await client.post("/orgs", json={"name": "Third"}, headers=_h(other))).json()
    assert (await _invite(client, third, "late@x.io")).status_code == 200


async def test_concurrent_invites_share_the_last_slot(client, sent_invites):
    import asyncio

    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    for i in range(19):
        assert (await _invite(client, org, f"p{i}@x.io")).status_code == 200
    answers = await asyncio.gather(*(_invite(client, org, f"racing{i}@x.io") for i in range(4)))
    assert sorted(r.status_code for r in answers) == [200, 429, 429, 429]
    assert len(sent_invites) == 20


async def test_a_refused_invite_request_costs_no_daily_slot(client, sent_invites):
    tok = await _otp(client, "tom@sd.io")
    org = (await client.post("/orgs", json={"name": "Superdesign"}, headers=_h(tok))).json()
    for _ in range(20):
        assert (await _invite(client, org, "tom@sd.io")).status_code == 409
    assert (await _invite(client, org, "bob@x.io")).status_code == 200
