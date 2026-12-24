"""Exercise both lock orders with independent PostgreSQL transactions."""

from __future__ import annotations

import asyncio

import pytest
from sqlmodel import select

from test_mcp_oauth import _register, _signed_in
from test_oauth_revocation import _approval, _exchange, _invalid_grant, _pending, _refresh
from treg.application import auth
from treg.domain.identity import session
from treg.infra.db import session_maker
from treg.models import OAuthCode, OAuthRefresh, User


@pytest.fixture
def local_postgres():
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires disposable PostgreSQL via TREG_TEST_DB_URL")
    assert engine.url.host in {"127.0.0.1", "localhost", "::1"}, "local test DB only"


async def _in_lock_order(monkeypatch, clients, first, second):
    acquired, contending = asyncio.Event(), asyncio.Event()
    lock = auth.lock_user

    async def ordered_lock(db, user_id):
        if acquired.is_set():
            contending.set()
            await lock(db, user_id)
        else:
            await lock(db, user_id)
            acquired.set()
            await contending.wait()

    monkeypatch.setattr(auth, "lock_user", ordered_lock)
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        a = group.create_task(clients.post(**first))
        await acquired.wait()
        b = group.create_task(clients.post(**second))
    return a.result(), b.result()


@pytest.mark.parametrize("revoke_first", [True, False])
@pytest.mark.parametrize("flow", ["refresh", "exchange", "approve"])
async def test_revocation_serializes_oauth_writes(local_postgres, clients, monkeypatch, flow, revoke_first):
    clients.headers.pop("X-Treg-Token")
    cookie, org_id = await _signed_in(clients)
    uid = session.read_session_claims(cookie)["uid"]
    client_id = await _register(clients)
    if flow == "approve":
        form, _ = _approval(client_id, org_id)
        oauth = {"url": "/oauth/authorize", "data": form}
    else:
        form = await _pending(clients, client_id, org_id)
        if flow == "refresh":
            form = _refresh(await _exchange(clients, form))
        oauth = {"url": "/oauth/token", "data": form}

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
