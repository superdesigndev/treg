"""A platform call on a provider with capped places takes its fair-share place before its reserve
(capacity.md "Fair share"): a refusal for a full provider moves no money, a wait that ends in a
place still serves the call, and the place goes back on every path."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import event, select

from treg import archive, audit
from treg.application.call import service as call_service
from treg.application.call.types import ReservationFailed
from treg.config import get_settings
from treg.domain.capacity.fair_share import ShareBusy, fair_share
from treg.domain.capacity.view import view as capacity_view
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import CallRecord, Hold

from test_marketplace_call import EP, EP_MICRO, _balance, _fake_relay, platform_on  # noqa: F401
from test_own_key_fallback import Provider, _own_key
from test_route_health import HEADERS, ROUTED
from test_routing import _relay_by_provider, enrichment_on  # noqa: F401

CALL = f"/call/{EP}?aweme_id=7"
OK = b'{"ok":true}'
MONEY = ("insert into hold", "delete from hold", "insert into ledgerentry", "update org ")


@pytest.fixture(autouse=True)
def _fresh_gate():
    fair_share.reset()
    call_service.provider_limiter.reset()
    yield
    fair_share.reset()
    call_service.provider_limiter.reset()
    get_settings.cache_clear()


def _cap(monkeypatch, provider: str, wait_s: str = "0.3") -> None:
    monkeypatch.setattr(capacity_view, "concurrency", lambda name, slot=None: 1 if name == provider else 0)
    monkeypatch.setenv("TREG_FAIR_SHARE_WAIT_S", wait_s)
    get_settings.cache_clear()


@pytest.fixture
def gated(platform_on, monkeypatch):
    _cap(monkeypatch, "tikhub")


@contextmanager
def _database():
    """Every message to the database inside the block: statements, and transaction ends."""
    seen: list[str] = []
    engine = infra_db._engine.sync_engine

    def statement(conn, cursor, text, parameters, context, executemany):
        seen.append(" ".join(text.lower().replace('"', "").split()))

    def begin(conn):
        seen.append("begin")

    def commit(conn):
        seen.append("commit")

    def rollback(conn):
        seen.append("rollback")

    hooks = (("before_cursor_execute", statement), ("begin", begin), ("commit", commit), ("rollback", rollback))
    for name, hook in hooks:
        event.listen(engine, name, hook)
    try:
        yield seen
    finally:
        for name, hook in hooks:
            event.remove(engine, name, hook)


def _money(seen: list[str]) -> list[str]:
    return [text for text in seen if text.startswith(MONEY)]


def _active(provider: str = "tikhub") -> int:
    pool = fair_share._pools.get(provider)
    return 0 if pool is None else pool.active


async def _holds() -> int:
    async with session_maker() as db:
        return len((await db.execute(select(Hold))).scalars().all())


async def _last_row() -> CallRecord:
    await audit.drain()
    async with session_maker() as db:
        return (await db.execute(select(CallRecord).order_by(CallRecord.id.desc()).limit(1))).scalar_one()


async def test_a_full_provider_refuses_without_touching_money(clients: AsyncClient, gated, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, OK))
    assert (await clients.get(CALL)).status_code == 200  # warm: first call bookkeeping is done
    await audit.drain()
    other = await fair_share.acquire("tikhub", -1, 1)
    with _database() as seen:
        r = await clients.get(CALL)
        await audit.drain()
    print(f"database messages for one refusal: {len(seen)}")
    assert r.status_code == 429, r.text
    assert r.json()["detail"] == {
        "error": "share_busy", "provider": "tikhub", "endpoint_id": EP, "active": 0, "retry_after_s": 2,
        "message": "tikhub is fully used; not charged, try again in 2 s"}
    assert (r.headers["Retry-After"], r.headers["X-Treg-Cost-Micro"]) == ("2", "0")
    assert _money(seen) == []
    row = await _last_row()
    assert (row.status_code, row.refused_by, row.cost_charged_micro) == (429, "capacity", 0)
    assert row.duration_ms >= 250, "the wait in line is on the record"
    assert "aweme_id" in row.error_request and "share_busy" in row.error_response
    assert _active() == 1, "only the other team's place is taken"
    other.release()


async def test_a_team_at_its_ceiling_is_refused_at_once_without_money(clients, gated, monkeypatch):
    async def over_ceiling(provider, team, cap, **kwargs):
        raise ShareBusy(provider, team, 4, 0.0, reason="team_ceiling")

    monkeypatch.setattr(fair_share, "acquire", over_ceiling)
    with _database() as seen:
        r = await clients.get(CALL)
    assert r.status_code == 429 and "largest share" in r.text
    assert _money(seen) == []


async def test_a_place_that_frees_within_the_wait_still_serves_the_call(clients, gated, monkeypatch):
    _cap(monkeypatch, "tikhub", "5")
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, OK))
    before = await _balance(clients)
    other = await fair_share.acquire("tikhub", -1, 1)
    asyncio.get_running_loop().call_later(0.3, other.release)
    with _database() as seen:
        r = await clients.get(CALL)
    assert r.status_code == 200, r.text
    assert int(r.headers["X-Treg-Smoothed"].split("share_wait=")[1]) >= 200
    assert sum(text.startswith("insert into hold") for text in seen) == 1
    assert before - await _balance(clients) == EP_MICRO
    assert (await _last_row()).duration_ms >= 200, "the wait still counts in the call's time"
    assert (_active(), await _holds()) == (0, 0)


@pytest.mark.parametrize("failure, status", [
    (ReservationFailed("insufficient_balance", status_code=402, detail={"error": "insufficient_balance"}), 402),
    (RuntimeError("database away"), None),
])
async def test_a_refused_or_crashed_reserve_returns_the_place_and_the_rate_token(
        clients, gated, monkeypatch, failure, status):
    monkeypatch.setattr(capacity_view, "rate_bucket", lambda *a, **k: ("tikhub", 1, 3600.0))

    async def fails(*args, **kwargs):
        assert _active() == 1, "the place comes before the money"
        raise failure

    monkeypatch.setattr(call_service, "_platform_reserve", fails)
    if status is None:
        with pytest.raises(RuntimeError):
            await clients.get(CALL)
    else:
        r = await clients.get(CALL)
        assert r.status_code == status
        assert (await _last_row()).refused_by == "balance"
    assert _active() == 0
    assert call_service.provider_limiter.pending_wait_s("tikhub", 1, 3600.0) == 0, "nothing was sent"


async def test_a_call_past_the_smoothers_cap_gives_back_no_token_it_never_took(clients, gated, monkeypatch):
    monkeypatch.setattr(capacity_view, "rate_bucket", lambda *a, **k: ("tikhub", 1, 3600.0))
    await call_service.provider_limiter.acquire("tikhub", 1, 3600.0)  # the only token of the hour

    async def refuses(*args, **kwargs):
        raise ReservationFailed("insufficient_balance", status_code=402, detail="empty")

    monkeypatch.setattr(call_service, "_platform_reserve", refuses)
    assert (await clients.get(CALL)).status_code == 402
    assert call_service.provider_limiter.pending_wait_s("tikhub", 1, 3600.0) > 3000


async def test_a_cancelled_reserve_returns_the_place(clients, gated, monkeypatch):
    entered = asyncio.Event()

    async def hangs(mk, caller, **kwargs):
        mk.payer_org_id = caller.org_id
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(call_service, "_platform_reserve", hangs)
    call = asyncio.create_task(clients.get(CALL))
    await asyncio.wait_for(entered.wait(), 5)
    assert _active() == 1
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert (_active(), await _holds()) == (0, 0)


async def test_a_call_cancelled_in_line_leaves_it_and_touches_no_money(clients, gated, monkeypatch):
    _cap(monkeypatch, "tikhub", "5")
    other = await fair_share.acquire("tikhub", -1, 1)
    with _database() as seen:
        call = asyncio.create_task(clients.get(CALL))
        while not fair_share._pools["tikhub"].line:
            await asyncio.sleep(0.01)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert fair_share._pools["tikhub"].line == []
    assert _money(seen) == []
    other.release()
    assert _active() == 0


async def test_a_slow_reserve_does_not_keep_the_place_from_other_teams(clients, gated, monkeypatch):
    """The place goes back after `_IDLE_PLACE_S`; the call takes one again before its relay."""
    monkeypatch.setattr(call_service, "_IDLE_PLACE_S", 0.05)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, OK))
    reserve, during = call_service._platform_reserve, []

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.2)
        during.append(_active())
        return await reserve(*args, **kwargs)

    monkeypatch.setattr(call_service, "_platform_reserve", slow)
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 200, r.text
    assert during == [0]
    assert before - await _balance(clients) == EP_MICRO
    assert (_active(), await _holds()) == (0, 0)


async def test_a_call_refused_after_its_place_went_back_closes_its_hold(clients, gated, monkeypatch):
    monkeypatch.setattr(call_service, "_IDLE_PLACE_S", 0.01)
    reserve, others = call_service._platform_reserve, []

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.1)
        others.append(await fair_share.acquire("tikhub", -1, 1))
        return await reserve(*args, **kwargs)

    monkeypatch.setattr(call_service, "_platform_reserve", slow)
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 429 and "share_busy" in r.text, r.text
    assert (await _balance(clients), await _holds()) == (before, 0)
    others[0].release()
    assert _active() == 0


async def test_a_relay_that_fails_returns_the_place_and_the_hold(clients, gated, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _fake_relay(0, raises=httpx.ReadTimeout("slow")))
    before = await _balance(clients)
    assert (await clients.get(CALL)).status_code >= 500
    assert (_active(), await _holds(), await _balance(clients)) == (0, 0, before)


async def test_a_routed_child_on_a_full_provider_moves_on_without_money(
        clients, enrichment_on, monkeypatch):
    _cap(monkeypatch, "leadmagic")
    calls: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "tomba": [(200, {"data": {"email": {"status": "valid", "score": 99}}})]}, calls))
    other = await fair_share.acquire("leadmagic", -1, 1)
    with _database() as seen:
        r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert sum(text.startswith("insert into hold") for text in seen) == 1, "only the child that was asked"
    assert (_active("leadmagic"), await _holds()) == (1, 0)
    other.release()


async def test_an_own_key_fallback_on_a_full_provider_keeps_the_own_answer_without_money(
        clients, gated, monkeypatch):
    await _own_key(clients)
    provider = Provider((402, b'{"detail":"no"}'))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    other = await fair_share.acquire("tikhub", -1, 1)
    with _database() as seen:
        r = await clients.get(CALL)
    assert r.status_code == 402 and provider.keys == ["own"]
    assert _money(seen) == []
    other.release()
    assert _active() == 0


async def test_a_stored_answer_is_served_while_the_provider_is_full(clients, gated, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_mode", "serve")
    assert archive.serving()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"comments":[{"cid":"1"}]}}'))
    assert (await clients.get(CALL)).status_code == 200
    await archive.drain()
    other = await fair_share.acquire("tikhub", -1, 1)
    started = time.monotonic()
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.headers["X-Treg-Cache"] == "hit", r.text
    assert time.monotonic() - started < 0.3, "a stored answer waits for no place"
    other.release()
