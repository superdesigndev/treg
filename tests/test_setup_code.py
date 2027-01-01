"""One-time setup codes: minted by a browser session, traded once by the CLI for the Default key."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pytest
from conftest import verified_session
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from treg.api import app
from treg.application import auth
from treg.domain.identity import session as sess
from treg.infra.db import session_maker
from treg.models import ApiKey, ApiKeyEvent, EnterpriseSSO, Ephemeral, Membership, Org, User
from treg.timeutil import utcnow_naive

EMAIL = "tim@superdesign.dev"


@pytest.fixture
async def browser(clients):
    """The team owner's browser: a session cookie and no key."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        c.cookies.set(sess.COOKIE, await _session(EMAIL))
        c.org = (await clients.get("/orgs")).json()[0]["slug"]
        yield c


async def _session(email, **claims):
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one()
        return sess.make_session(user.id, token_version=user.token_version, **claims)


async def _change(model, where, **values):
    async with session_maker() as db:
        row = (await db.execute(select(model).where(where))).scalars().one()
        for name, value in values.items():
            setattr(row, name, value)
        db.add(row)
        await db.commit()


async def _mint(browser):
    r = await browser.post("/auth/setup-code", json={"org": browser.org})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()["code"]


async def _exchange(code, **body):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as cli:
        return await cli.post("/auth/setup-code/exchange", json={"code": code, **body})


async def test_code_signs_in_once_and_is_stored_only_as_a_hash(browser):
    code = await _mint(browser)
    async with session_maker() as db:
        rows = (await db.execute(select(Ephemeral).where(Ephemeral.ns == auth.SETUP_CODE_NS))).scalars().all()
    assert len(rows) == 1 and code not in json.dumps([rows[0].k, rows[0].v])

    r = await _exchange(code)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    got = r.json()
    assert (got["email"], got["active_org"]) == (EMAIL, browser.org)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry",
                           headers={"X-Treg-Token": got["token"]}) as cli:
        me = (await cli.get("/auth/me")).json()
    assert (me["email"], me["org"]) == (EMAIL, browser.org)

    again = await _exchange(code)
    assert again.status_code == 400 and again.headers["x-treg-error-code"] == "invalid_setup_code"
    async with session_maker() as db:
        events = (await db.execute(select(ApiKeyEvent.action))).scalars().all()
    assert events.count("setup_code_used") == 1


async def test_concurrent_exchanges_have_one_winner(browser):
    code = await _mint(browser)
    answers = await asyncio.gather(*(_exchange(code) for _ in range(8)))
    assert sorted(r.status_code for r in answers) == [200] + [400] * 7


async def test_two_codes_are_independent(browser):
    first, second = await _mint(browser), await _mint(browser)
    assert (await _exchange(second)).status_code == 200
    assert (await _exchange(first)).status_code == 200


async def test_get_never_uses_a_code(browser):
    code = await _mint(browser)
    for path in ("/auth/setup-code/exchange", f"/auth/setup-code/exchange?code={code}"):
        assert (await browser.get(path)).status_code == 405
        assert (await browser.head(path)).status_code == 405
    assert (await _exchange(code)).status_code == 200


async def test_another_signed_in_account_is_refused_and_the_code_survives(browser):
    code = await _mint(browser)
    r = await _exchange(code, signed_in_as="other@example.com")
    assert r.status_code == 409 and r.headers["x-treg-error-code"] == "other_account"
    assert EMAIL not in r.text
    assert (await _exchange(code, signed_in_as=EMAIL.upper())).status_code == 200


async def test_a_failed_commit_leaves_the_code_usable(browser, monkeypatch):
    code = await _mint(browser)
    real = AsyncSession.commit

    async def fail_the_exchange(self):
        if any(isinstance(row, ApiKeyEvent) for row in self.new):
            raise OperationalError("commit", {}, Exception("down"))
        await real(self)

    monkeypatch.setattr(AsyncSession, "commit", fail_the_exchange)
    r = await _exchange(code)
    assert r.status_code == 503 and "token" not in r.json()
    monkeypatch.undo()
    assert (await _exchange(code)).status_code == 200


async def test_expired_malformed_and_unknown_codes_read_the_same(browser):
    code = await _mint(browser)
    await _change(Ephemeral, Ephemeral.ns == auth.SETUP_CODE_NS,
                  expires_at=utcnow_naive() - timedelta(seconds=1))
    answers = [await _exchange(c) for c in (code, "tsc_" + "a" * 20, "nonsense", "")]
    assert {(r.status_code, r.text) for r in answers} == {(400, answers[0].text)}


@pytest.mark.parametrize("change, status, kind, undo", [
    (lambda: _change(User, User.email == EMAIL, suspended=True), 400, "invalid_setup_code",
     lambda: _change(User, User.email == EMAIL, suspended=False)),
    (lambda: _change(User, User.email == EMAIL, token_version=7), 400, "invalid_setup_code", None),
    (lambda: _change(ApiKey, ApiKey.kind == "default_human", default_generation=7), 400, "invalid_setup_code", None),
    (lambda: _change(ApiKey, ApiKey.kind == "default_human", state="disabled"), 409, "default_key_disabled",
     lambda: _change(ApiKey, ApiKey.kind == "default_human", state="active")),
    (lambda: _change(Org, Org.id > 0, suspended=True), 403, "org_suspended",
     lambda: _change(Org, Org.id > 0, suspended=False)),
], ids=["user suspended", "all sessions revoked", "key rotated", "key disabled", "team suspended"])
async def test_exchange_rechecks_what_changed_since_the_copy(browser, change, status, kind, undo):
    code = await _mint(browser)
    await change()
    r = await _exchange(code)
    assert (r.status_code, r.headers["x-treg-error-code"]) == (status, kind), r.text
    if undo is not None:
        await undo()
        assert (await _exchange(code)).status_code == 200



def _after_rate_check(monkeypatch, act):
    """Run `act` between the mint's rate check and its own transaction."""
    real = auth.ratestore.rate_check

    async def checked(*args, **kwargs):
        allowed = await real(*args, **kwargs)
        await args[0].commit()
        await act()
        return allowed

    monkeypatch.setattr(auth.ratestore, "rate_check", checked)



async def test_a_session_expiring_while_minting_never_drops_the_sso_limit(browser, monkeypatch):
    _, org_id = await _member(browser, role="member")
    browser.cookies.set(sess.COOKIE, await _session("member@example.com", sso_org_id=org_id))
    real, late = time.time, []
    monkeypatch.setattr(sess.time, "time", lambda: real() + (sess.TTL_SECONDS + 60 if late else 0))

    async def expire():
        late.append(True)

    _after_rate_check(monkeypatch, expire)
    r = await browser.post("/auth/setup-code", json={"org": browser.org})
    assert r.status_code == 401, r.text


async def _member(browser, email="member@example.com", role="viewer"):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        await verified_session(c, email)
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one()
        org = (await db.execute(select(Org).where(Org.slug == browser.org))).scalar_one()
        db.add(Membership(user_id=user.id, org_id=org.id, role=role, token_hash=""))
        await db.commit()
    return user.id, org.id


async def test_a_viewer_can_use_one_until_removed_from_the_team(browser):
    user_id, org_id = await _member(browser)
    browser.cookies.set(sess.COOKIE, await _session("member@example.com"))
    assert (await _exchange(await _mint(browser))).status_code == 200
    code = await _mint(browser)
    async with session_maker() as db:
        for model, where in ((ApiKey, ApiKey.membership_id.in_(select(Membership.id).where(
                Membership.user_id == user_id, Membership.org_id == org_id))),
                (Membership, (Membership.user_id == user_id) & (Membership.org_id == org_id))):
            for row in (await db.execute(select(model).where(where))).scalars().all():
                if model is ApiKey:
                    row.membership_id, row.state = None, "revoked"
                else:
                    await db.delete(row)
            await db.flush()
        await db.commit()
    r = await _exchange(code)
    assert (r.status_code, r.headers["x-treg-error-code"]) == (403, "not_member")


async def test_sso_team_needs_an_sso_session_and_keeps_its_proof(browser):
    _, org_id = await _member(browser, role="member")
    browser.cookies.set(sess.COOKIE, await _session("member@example.com"))
    before = await _mint(browser)
    async with session_maker() as db:
        db.add(EnterpriseSSO(org_id=org_id, plan="sso", subscription_status="active", enforced=True))
        await db.commit()
    assert (await _exchange(before)).headers["x-treg-error-code"] == "sign_in_through_sso"
    await _change(EnterpriseSSO, EnterpriseSSO.org_id == org_id, enforced=False)
    assert (await _exchange(before)).status_code == 200
    await _change(EnterpriseSSO, EnterpriseSSO.org_id == org_id, enforced=True)
    assert (await browser.post("/auth/setup-code", json={"org": browser.org})).status_code == 403

    browser.cookies.set(sess.COOKIE, await _session("member@example.com", sso_org_id=org_id))
    token = (await _exchange(await _mint(browser))).json()["token"]
    assert sess.read_identity_claims(token)["sso_org_id"] == org_id


async def test_an_sso_session_reaches_no_other_team(browser):
    browser.cookies.set(sess.COOKIE, await _session(EMAIL, sso_org_id=9999))
    for org in (browser.org, "no-such-team"):
        r = await browser.post("/auth/setup-code", json={"org": org})
        assert (r.status_code, r.headers["x-treg-error-code"]) == (403, "not_member")


async def test_only_a_same_origin_browser_session_can_mint(clients, browser):
    body = {"org": browser.org}
    clients.cookies.clear()
    assert (await clients.post("/auth/setup-code", json=body)).status_code == 401
    r = await browser.post("/auth/setup-code", json=body, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert (await browser.post("/auth/setup-code", json={"org": "someone-elses"})).status_code == 403


async def test_a_disabled_key_gives_no_code(browser):
    await _mint(browser)
    await _change(ApiKey, ApiKey.kind == "default_human", state="disabled")
    r = await browser.post("/auth/setup-code", json={"org": browser.org})
    assert r.status_code == 409 and "code" not in r.json()


async def test_both_doors_are_rate_limited(browser, monkeypatch):
    monkeypatch.setattr(auth, "SETUP_CODE_MAX_PER_USER", 2)
    monkeypatch.setattr(auth, "SETUP_CODE_MAX_TRIES_PER_IP", 2)
    code, _ = await _mint(browser), await _mint(browser)
    assert (await browser.post("/auth/setup-code", json={"org": browser.org})).status_code == 429
    for _ in range(2):
        assert (await _exchange("nonsense")).status_code == 400
    assert (await _exchange(code)).status_code == 429
    monkeypatch.setattr(auth, "SETUP_CODE_MAX_TRIES_PER_IP", 3)
    assert (await _exchange(code)).status_code == 200
