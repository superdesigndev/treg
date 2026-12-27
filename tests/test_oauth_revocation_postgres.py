"""Exercise both lock orders with independent PostgreSQL transactions."""

from __future__ import annotations

import asyncio
from functools import partial

import pytest
from sqlmodel import select

from test_enterprise_sso import profile, signin, team
from test_mcp_oauth import _register, _signed_in
from test_oauth_revocation import _approval, _exchange, _invalid_grant, _join, _pending, _refresh, _two_teams
from treg.application import auth, enterprise_sso
from treg.domain.governance import teams
from treg.domain.identity import mcp_oauth, session
from treg.infra.db import session_maker
from treg.models import Membership, OAuthCode, OAuthRefresh, User
from treg.timeutil import utcnow_naive


@pytest.fixture
def local_postgres():
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires disposable PostgreSQL via TREG_TEST_DB_URL")
    assert engine.url.host in {"127.0.0.1", "localhost", "::1"}, "local test DB only"


async def _race(monkeypatch, first, second):
    acquired, contending = asyncio.Event(), asyncio.Event()
    holding = None
    locks = {}

    async def ordered_lock(db, user_id):
        nonlocal holding
        locks.setdefault(db, []).append(user_id)
        if acquired.is_set():
            if not contending.is_set():
                assert db is not holding and user_id == locks[holding][0]
                contending.set()
            await lock(db, user_id)
        else:
            await lock(db, user_id)
            holding = db
            acquired.set()
            await contending.wait()

    lock = auth.lock_user
    with monkeypatch.context() as patch:
        patch.setattr(auth, "lock_user", ordered_lock)
        patch.setattr(teams, "lock_user", ordered_lock)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            a = group.create_task(first())
            await acquired.wait()
            b = group.create_task(second())
    assert len(locks) == 2
    assert all(ids == sorted(ids) for ids in locks.values())
    return a.result(), b.result()


async def _in_lock_order(monkeypatch, clients, first, second):
    return await _race(monkeypatch, partial(clients.request, **{"method": "POST", **first}),
                       partial(clients.request, **{"method": "POST", **second}))


async def _oauth_request(clients, org_id, flow):
    client_id = await _register(clients)
    if flow == "approve":
        form, _ = _approval(client_id, org_id)
        return {"url": "/oauth/authorize", "data": form}
    form = await _pending(clients, client_id, org_id)
    if flow == "refresh":
        form = _refresh(await _exchange(clients, form))
    return {"url": "/oauth/token", "data": form}


@pytest.mark.parametrize("revoke_first", [True, False])
@pytest.mark.parametrize("flow", ["refresh", "exchange", "approve"])
async def test_revocation_serializes_oauth_writes(local_postgres, clients, monkeypatch, flow, revoke_first):
    clients.headers.pop("X-Treg-Token")
    cookie, org_id = await _signed_in(clients)
    uid = session.read_session_claims(cookie)["uid"]
    oauth = await _oauth_request(clients, org_id, flow)

    revoke = {"url": "/auth/revoke-tokens"}
    if revoke_first:
        revoked, result = await _in_lock_order(monkeypatch, clients, revoke, oauth)
        if flow == "approve":
            assert result.status_code == 401
        else:
            _invalid_grant(result)
    else:
        result, revoked = await _in_lock_order(monkeypatch, clients, oauth, revoke)
        assert result.status_code == (302 if flow == "approve" else 200)
    assert revoked.status_code == 200
    async with session_maker() as db:
        assert not (await db.execute(select(OAuthCode.id).where(OAuthCode.user_id == uid))).first()
        assert not (await db.execute(select(OAuthRefresh.id).where(
            OAuthRefresh.user_id == uid, OAuthRefresh.retired_at.is_(None)))).first()


@pytest.mark.parametrize("remove_first", [True, False])
@pytest.mark.parametrize("flow", ["refresh", "exchange", "approve", "move_in", "move_out"])
async def test_removal_serializes_oauth_writes(local_postgres, clients, monkeypatch, flow, remove_first):
    uid, org_id, personal = await _two_teams(clients)
    remove = {"method": "DELETE", "url": f"/orgs/{org_id}/members/{uid}"}
    if flow.startswith("move"):
        source, target = (org_id, personal) if flow == "move_out" else (personal, org_id)
        await _exchange(clients, await _pending(clients, await _register(clients), source))
        family = (await auth.list_oauth_grants(uid))[0]["grant"]
        oauth = {"url": f"/oauth/grants/{family}/team", "json": {"team": str(target)},
                 "headers": {"X-Treg-Token": ""}}
    else:
        oauth = await _oauth_request(clients, org_id, flow)
    if remove_first:
        removed, result = await _in_lock_order(monkeypatch, clients, remove, oauth)
        if flow == "approve":
            assert result.status_code == 302 and "error=access_denied" in result.headers["location"]
        elif flow.startswith("move"):
            assert result.status_code == 404
        else:
            _invalid_grant(result)
    else:
        result, removed = await _in_lock_order(monkeypatch, clients, oauth, remove)
        if flow == "approve":
            assert result.status_code == 302 and "code=" in result.headers["location"]
        else:
            assert result.status_code == 200
    assert removed.json() == {"removed": uid}
    survives = flow == ("move_in" if remove_first else "move_out")
    async with session_maker() as db:
        assert not await db.scalar(select(OAuthCode.id))
        live = (await db.scalars(select(OAuthRefresh.family_id).where(OAuthRefresh.retired_at.is_(None)))).all()
        assert live == ([family] if survives else [])
        if survives:
            assert await mcp_oauth.family_org(family, db) == personal


@pytest.mark.parametrize("revoke_first", [True, False])
async def test_revoke_cannot_miss_a_racing_successor(local_postgres, clients, monkeypatch, revoke_first):
    _, org_id = await _signed_in(clients)
    refresh = await _oauth_request(clients, org_id, "refresh")
    revoke = {"url": "/oauth/revoke", "data": {"token": refresh["data"]["refresh_token"]}}
    if revoke_first:
        revoked, result = await _in_lock_order(monkeypatch, clients, revoke, refresh)
        _invalid_grant(result)
    else:
        result, revoked = await _in_lock_order(monkeypatch, clients, refresh, revoke)
        assert result.status_code == 200
        _invalid_grant(await clients.post("/oauth/token", data=_refresh(result.json())))
    assert revoked.status_code == 200 and revoked.json() == {"ok": True}
    async with session_maker() as db:
        assert not await db.scalar(select(OAuthRefresh.id).where(OAuthRefresh.retired_at.is_(None)))


@pytest.mark.parametrize("leave", [False, True])
@pytest.mark.parametrize("change", ["reinvite", "promote"])
async def test_waiting_request_rechecks_membership_and_role(local_postgres, clients, monkeypatch, leave, change):
    uid, org_id, _ = await _two_teams(clients)
    path = f"/orgs/{org_id}/members/{uid}"
    lock = teams.lock_user
    reached, resume = asyncio.Event(), asyncio.Event()

    async def pause(db, user_id):
        reached.set()
        await resume.wait()
        await lock(db, user_id)

    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        with monkeypatch.context() as patch:
            patch.setattr(teams, "lock_user", pause)
            stale = group.create_task(clients.post(f"/orgs/{org_id}/leave", headers={
                "X-Treg-Token": "", "X-Treg-Org": str(org_id)}) if leave else clients.delete(path))
            await reached.wait()
        if change == "reinvite":
            assert (await clients.delete(path)).status_code == 200
            key = await _join(clients, org_id)
        else:
            assert (await clients.patch(path, json={"role": "owner"})).status_code == 200
            owner_id = session.read_identity_claims(clients.headers["X-Treg-Token"])["uid"]
            demoted = await clients.patch(f"/orgs/{org_id}/members/{owner_id}", json={"role": "member"})
            assert demoted.status_code == 200
        pending = await _pending(clients, await _register(clients), org_id)
        resume.set()
    if change == "reinvite":
        assert stale.result().status_code == 404
        assert (await clients.get("/auth/me", headers={"X-Treg-Token": key})).status_code == 200
    else:
        assert stale.result().status_code == (409 if leave else 403)
    await _exchange(clients, pending)


@pytest.mark.parametrize("batch_first", [True, False])
@pytest.mark.parametrize("source", ["roster", "webhook", "api", "subscription"])
async def test_batch_removal_and_single_user_webhook(local_postgres, clients, monkeypatch, batch_first, source):
    org_id = await team(clients, plan="sso_directory")
    directory = {"id": "directory", "organization_id": "org_workos_1"}
    members = [User(email=f"member{i}@example.com", email_verified_at=utcnow_naive()) for i in range(3)]
    async with session_maker() as db:
        db.add_all(members)
        await db.commit()
    roster = []
    for member in reversed(members):
        person = dict(profile(email=member.email), id=f"profile{member.id}", idp_id=f"idp{member.id}")
        await signin(org_id, person, proven_user_id=member.id)
        roster.append({"id": f"record{member.id}", "idp_id": person["idp_id"], "email": person["email"],
                       "state": "inactive", "organization_id": "org_workos_1", "directory_id": "directory"})
    await enterprise_sso.apply_directory_event({"event": "dsync.activated", "id": "start", "data": directory})

    async def batch():
        if source == "roster":
            await enterprise_sso.reconcile_directory(org_id, "directory", roster[:-1], 1000)
        elif source == "webhook":
            await enterprise_sso.apply_directory_event({"event": "dsync.deleted", "id": "end", "data": directory})
        elif source == "api":
            await enterprise_sso.deactivate_directory_from_api(org_id, "org_workos_1")
        else:
            async with session_maker() as db:
                await enterprise_sso.remove_sso_created_memberships(db, org_id)
                await db.commit()

    single = partial(enterprise_sso.apply_directory_event,
                     {"event": "dsync.user.deleted", "id": "remove", "data": roster[-1]})
    await _race(monkeypatch, *(batch, single) if batch_first else (single, batch))
    async with session_maker() as db:
        assert not await db.scalar(select(Membership.id).where(Membership.user_id.in_([m.id for m in members])))


async def test_concurrent_revocations_only_issue_one_session(local_postgres, clients, monkeypatch):
    clients.headers.pop("X-Treg-Token")
    cookie, _ = await _signed_in(clients)
    claims = session.read_session_claims(cookie)
    revoke = {"url": "/auth/revoke-tokens"}
    first, second = await _in_lock_order(monkeypatch, clients, revoke, revoke)
    assert first.status_code == 200
    assert second.status_code == 401 and session.COOKIE not in second.cookies
    async with session_maker() as db:
        assert (await db.get(User, claims["uid"])).token_version == claims["tv"] + 1


async def test_four_parallel_exchanges_consume_one_code(local_postgres, clients, monkeypatch):
    _, org_id = await _signed_in(clients)
    form = await _pending(clients, await _register(clients), org_id)
    barrier = asyncio.Barrier(4)
    lock = auth.lock_user

    async def after_lookup(db, user_id):
        await barrier.wait()
        await lock(db, user_id)

    monkeypatch.setattr(auth, "lock_user", after_lookup)
    async with asyncio.timeout(10):
        results = await asyncio.gather(*(clients.post("/oauth/token", data=form) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [200, 400, 400, 400]
    for response in results:
        if response.status_code == 400:
            _invalid_grant(response)
    async with session_maker() as db:
        assert (await db.execute(select(OAuthRefresh.org_id))).scalars().all() == [org_id]
        assert not (await db.execute(select(OAuthCode.id))).first()
