"""A settle the database did not take is written later, exactly once, instead of being refunded.

The request path tries a close twice; past that the close goes to `settle_retry`, and each settle
in it leaves a pending-settle mark in the shared store that the stale-hold reaper reads, so a
process that dies with the close still queued does not turn it into a refund.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from treg.application.call import settle as call_settle
from treg.application.call import settle_retry
from treg.domain import money as ledger
from treg.infra import pending_settle
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry

from test_marketplace_call import EP, EP_MICRO, platform_on  # noqa: F401 — fixture reuse


def _statement_timeout() -> DBAPIError:
    error = AsyncAdapt_asyncpg_dbapi.Error("canceling statement due to statement timeout")
    error.sqlstate = "57014"
    return DBAPIError(None, None, error)


def _pool_timeout() -> PoolTimeoutError:
    return PoolTimeoutError("QueuePool limit of size 4 overflow 8 reached, connection timed out")


async def _crash() -> None:
    """The process goes away: what it had queued is gone, the store's marks stay."""
    task, settle_retry._task = settle_retry._task, None
    if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    settle_retry._queue.clear()
    settle_retry._trying[0] = 0


@pytest.fixture(autouse=True)
async def _nothing_queued_between_tests():
    await _crash()
    yield
    await _crash()


def _fail_request_settles(monkeypatch, fault) -> list[int]:
    """Both of the request path's settle transactions fail with `fault`."""
    calls: list[int] = []

    async def failing(*args, **kwargs):
        calls.append(1)
        raise fault()

    monkeypatch.setattr(ledger, "settle_in_transaction", failing)
    return calls


async def _org(clients) -> tuple[int, int]:
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    return org_id, (await clients.get(f"/orgs/{org_id}/balance")).json()["balance_micro"]


async def _state(org_id: int) -> tuple[list[str], list[tuple[str, str, dict]], int]:
    async with session_maker() as db:
        holds = (await db.execute(select(Hold.id).where(Hold.org_id == org_id))).scalars().all()
        entries = (await db.execute(
            select(LedgerEntry).where(LedgerEntry.org_id == org_id,
                                      LedgerEntry.kind.in_(("settle", "release")))
            .order_by(LedgerEntry.created_at))).scalars().all()
        balance = await ledger.balance_of(db, org_id)
    return list(holds), [(e.kind, e.call_id, e.meta or {}) for e in entries], balance


async def _age(call_id: str) -> None:
    async with session_maker() as db:
        row = await db.get(Hold, call_id)
        row.created_at = row.created_at - timedelta(seconds=ledger.hold_ttl_s() + 5)
        db.add(row)
        await db.commit()


async def _failed_call(clients, monkeypatch, fault=_statement_timeout) -> str:
    calls = _fail_request_settles(monkeypatch, fault)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and len(calls) == 2
    # Answered as what the settle will charge, as an unconfirmed allowance charge is.
    assert r.headers["X-Treg-Cost-Micro"] == str(EP_MICRO)
    return r.headers["X-Treg-Call-Id"]


async def test_a_settle_the_statement_timeout_cancelled_twice_is_written_by_the_retry(
    clients, platform_on, monkeypatch,
):
    org_id, before = await _org(clients)
    call_id = await _failed_call(clients, monkeypatch)
    assert await _state(org_id) == ([call_id], [], before - EP_MICRO)
    assert set(await pending_settle.read([call_id])) == {call_id}
    assert settle_retry.queued() == 1

    assert await settle_retry.drain() == 0
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", call_id)]
    assert balance == before - EP_MICRO
    assert await pending_settle.read([call_id]) == {}


async def test_the_retry_backs_off_through_pool_timeouts_until_the_settle_lands(
    clients, platform_on, monkeypatch,
):
    org_id, before = await _org(clients)
    monkeypatch.setattr(settle_retry, "_FIRST_PAUSE_S", 0.01)
    original = ledger.close_holds_claimed_in_transaction
    tries: list[int] = []

    async def busy_twice(*args, **kwargs):
        tries.append(1)
        if len(tries) <= 2:
            raise _pool_timeout()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ledger, "close_holds_claimed_in_transaction", busy_twice)
    call_id = await _failed_call(clients, monkeypatch, _pool_timeout)
    deadline = time.monotonic() + 5
    while settle_retry.queued() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert settle_retry.queued() == 0 and len(tries) == 3
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", call_id)]
    assert balance == before - EP_MICRO


async def test_a_crash_between_attempts_leaves_the_reaper_to_settle_not_refund(
    clients, platform_on, monkeypatch,
):
    org_id, before = await _org(clients)
    call_id = await _failed_call(clients, monkeypatch)
    await _crash()
    await _age(call_id)
    async with session_maker() as db:  # the team's next reserve reaps its stale holds
        nxt = await ledger.reserve(db, org_id, "e.next", 10)
    holds, entries, balance = await _state(org_id)
    assert holds == [nxt]
    assert [(k, c) for k, c, _ in entries] == [("settle", call_id)]
    assert entries[0][2]["settled_by"] == "stale_hold_reaper"
    assert balance == before - EP_MICRO - 10
    assert await pending_settle.read([call_id]) == {}


async def test_a_retry_after_the_reaper_settled_charges_nothing_more(
    clients, platform_on, monkeypatch, caplog,
):
    org_id, before = await _org(clients)
    call_id = await _failed_call(clients, monkeypatch)
    await _age(call_id)
    async with session_maker() as db:
        await ledger.reap_stale_holds(db, org_id=org_id)
    assert await settle_retry.drain() == 0
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", call_id)]
    assert balance == before - EP_MICRO
    assert "settle_retry outcome=closed_elsewhere" in caplog.text


async def test_a_settle_whose_commit_answer_was_lost_is_not_charged_again(
    clients, platform_on, monkeypatch,
):
    """The first transaction committed, then the driver reported a timeout: the retries find the
    hold claimed and write nothing."""
    org_id, before = await _org(clients)
    original = ledger.settle_in_transaction

    async def committed_then_failed(db, *args, **kwargs):
        await original(db, *args, **kwargs)
        await db.commit()
        raise _statement_timeout()

    monkeypatch.setattr(ledger, "settle_in_transaction", committed_then_failed)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200
    call_id = r.headers["X-Treg-Call-Id"]
    assert await settle_retry.drain() == 0
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", call_id)]
    assert balance == before - EP_MICRO


async def test_a_hold_with_no_mark_is_still_refunded_by_the_reaper(
    clients, platform_on, monkeypatch,
):
    """The store did not take the mark and the process went away: the old refund, which the
    ledger names (`stale_hold_reaped`) so unbilled answers can be counted."""
    org_id, before = await _org(clients)

    async def store_down(items):
        list(items)
        return False

    monkeypatch.setattr(pending_settle, "remember", store_down)
    call_id = await _failed_call(clients, monkeypatch)
    await _crash()
    await _age(call_id)
    async with session_maker() as db:
        await ledger.reap_stale_holds(db, org_id=org_id)
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("release", call_id)]
    assert entries[0][2]["reason"] == "stale_hold_reaped"
    assert balance == before


async def test_a_mark_the_reaper_cannot_settle_is_released_and_the_reserve_goes_on(
    clients, platform_on, monkeypatch,
):
    org_id, before = await _org(clients)
    call_id = await _failed_call(clients, monkeypatch)
    await _crash()
    await _age(call_id)

    async def broken(*args, **kwargs):
        raise RuntimeError("settle bug")

    monkeypatch.setattr(ledger, "_settle_claimed", broken)
    async with session_maker() as db:
        nxt = await ledger.reserve(db, org_id, "e.next", 10)
    holds, entries, balance = await _state(org_id)
    assert holds == [nxt] and [(k, c) for k, c, _ in entries] == [("release", call_id)]
    assert balance == before - 10
    assert await pending_settle.read([call_id]) == {}


@pytest.mark.parametrize("charge", [True, False])
async def test_a_routed_batch_that_failed_to_close_is_closed_once_by_the_retry(
    clients, platform_on, monkeypatch, charge,
):
    org_id, before = await _org(clients)
    async with session_maker() as db:
        first = await ledger.reserve(db, org_id, "e.child", 500)
        second = await ledger.reserve(db, org_id, "e.child", 700)
    items = [
        call_settle.DeferredSettle(
            call_id=call_id, billable=True, actual_micro=actual, archive_use=None,
            reason="", meta={"provider": "p"}, payer_org_id=org_id, reserved_micro=reserved,
            reserved_at=time.monotonic(), endpoint_id="e.child")
        for call_id, actual, reserved in ((first, 400, 500), (second, None, 700))
    ]

    async def busy(*args, **kwargs):
        raise _pool_timeout()

    monkeypatch.setattr(ledger, "close_holds_in_transaction", busy)
    charged = await call_settle.close_deferred(items, charge=charge, why="routed_call_failed")
    assert charged == (ledger.with_margin(400) + 700 if charge else 0)
    assert set(await pending_settle.read([first, second])) == ({first, second} if charge else set())

    assert await settle_retry.drain() == 0
    holds, entries, balance = await _state(org_id)
    kind = "settle" if charge else "release"
    assert holds == [] and sorted((k, c) for k, c, _ in entries) == sorted(
        [(kind, first), (kind, second)])
    assert balance == before - charged
    assert await pending_settle.read([first, second]) == {}


async def test_a_store_that_hangs_costs_the_reaper_one_short_wait_and_releases(
    clients, platform_on, monkeypatch,
):
    """The reaper reads marks inside the reserve's session: a hanging store must not keep that
    connection longer than the read's own bound."""
    from treg.infra import kv

    org_id, before = await _org(clients)
    call_id = await _failed_call(clients, monkeypatch)
    await _crash()
    await _age(call_id)

    async def hang(keys):
        await asyncio.sleep(30)

    monkeypatch.setattr(kv.store(), "get_texts", hang)
    started = time.monotonic()
    async with session_maker() as db:
        await ledger.reap_stale_holds(db, org_id=org_id)
    assert time.monotonic() - started < 1.0
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("release", call_id)]
    assert balance == before


async def test_the_reaper_settling_a_marked_hold_also_marks_the_paid_question(
    clients, platform_on, monkeypatch,
):
    """A charged archived question must still count as paid, or the team's next hit of it is
    charged in full again."""
    from treg.models import ArchiveKeyOrg

    org_id, before = await _org(clients)
    async with session_maker() as db:
        child = await ledger.reserve(db, org_id, "e.child", 500)
    item = call_settle.DeferredSettle(
        call_id=child, billable=True, actual_micro=400, archive_use=(org_id, "paid-key"),
        reason="", meta={"provider": "p"}, payer_org_id=org_id, reserved_micro=500,
        reserved_at=time.monotonic(), endpoint_id="e.child")

    async def busy(*args, **kwargs):
        raise _pool_timeout()

    monkeypatch.setattr(ledger, "close_holds_in_transaction", busy)
    await call_settle.close_deferred([item], charge=True)
    await _crash()
    await _age(child)
    async with session_maker() as db:
        await ledger.reap_stale_holds(db, org_id=org_id)
        marks = (await db.execute(select(ArchiveKeyOrg.key_hash, ArchiveKeyOrg.calls).where(
            ArchiveKeyOrg.org_id == org_id))).all()
    holds, entries, balance = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", child)]
    assert entries[0][2]["settled_by"] == "stale_hold_reaper"
    assert balance == before - ledger.with_margin(400)
    assert [tuple(m) for m in marks] == [("paid-key", 1)]


async def test_a_reaper_settle_that_overran_its_hold_freezes_the_allowance_counter(
    clients, platform_on, monkeypatch,
):
    """A settle past its hold may have spent credit the team's allowance counter still offers:
    the reaper asks, as every settle does, and hands over the freeze after its commit."""
    org_id, _ = await _org(clients)
    async with session_maker() as db:
        child = await ledger.reserve(db, org_id, "e.child", 500)
    item = call_settle.DeferredSettle(
        call_id=child, billable=True, actual_micro=900, archive_use=None, reason="",
        meta={"provider": "p"}, payer_org_id=org_id, reserved_micro=500,
        reserved_at=time.monotonic(), endpoint_id="e.child")

    async def busy(*args, **kwargs):
        raise _pool_timeout()

    monkeypatch.setattr(ledger, "close_holds_in_transaction", busy)
    await call_settle.close_deferred([item], charge=True)
    await _crash()
    await _age(child)
    asked, frozen = [], []

    async def overran(db, org, charged, reserved):
        asked.append((org, charged, reserved))
        return charged > reserved

    monkeypatch.setattr(ledger, "_owed_settle_hooks", ledger._owed_settle_hooks._replace(
        overran=overran, freeze=frozen.append))
    async with session_maker() as db:
        await ledger.reap_stale_holds(db, org_id=org_id)
    assert asked == [(org_id, ledger.with_margin(900), 500)]
    assert frozen == [org_id]


async def test_the_reaper_settling_an_overflow_call_records_its_spend(clients, platform_on):
    """The aggregator's daily budget counts what an overflow call cost, whichever path settles it."""
    from treg.domain.capacity import overflow_spend

    org_id, _ = await _org(clients)
    async with session_maker() as db:
        call_id = await ledger.reserve(db, org_id, "e.overflow", 500)
    await settle_retry.hand_over(settle_retry.Retry(
        closes=[ledger.HoldClose(call_id, True, 450, "", {"provider": "p"})],
        payer_org_ids=[org_id], reserved_micro=[500], archive_uses=[None],
        overflow_spend=("agg-test", 450, 20), what="e.overflow"))
    await _crash()
    await _age(call_id)
    async with session_maker() as db:
        await ledger.reap_stale_holds(db, org_id=org_id)
        assert await overflow_spend.spent_today(db, "agg-test") == 450
    holds, entries, _ = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", call_id)]


async def test_a_retry_cancelled_while_its_session_closes_still_hands_over_the_freeze(
    clients, platform_on, monkeypatch,
):
    """The freeze is owed from the commit on: a cancel during the session's cleanup must not lose
    it, since the requeued close finds its hold gone."""
    from contextlib import asynccontextmanager

    from treg.infra import money_session as money_session_module

    org_id, _ = await _org(clients)
    async with session_maker() as db:
        call_id = await ledger.reserve(db, org_id, "e.over", 500)
    frozen: list[int] = []

    async def overran(db, org, charged, reserved):
        return charged > reserved

    monkeypatch.setattr(settle_retry.allowance_runtime, "overran", overran)
    monkeypatch.setattr(settle_retry.allowance_runtime, "freeze",
                        lambda org: frozen.append(org))
    real = money_session_module.money_session

    @asynccontextmanager
    async def cancelled_on_close(session):
        async with real(session) as db:
            yield db
        raise asyncio.CancelledError()

    monkeypatch.setattr(settle_retry, "money_session", cancelled_on_close)
    item = settle_retry.Retry(
        closes=[ledger.HoldClose(call_id, True, 900, "", {"provider": "p"})],
        payer_org_ids=[org_id], reserved_micro=[500], archive_uses=[None], what="e.over")
    with pytest.raises(asyncio.CancelledError):
        await settle_retry._attempt(item)
    assert frozen == [org_id]
    holds, entries, _ = await _state(org_id)
    assert holds == [] and [(k, c) for k, c, _ in entries] == [("settle", call_id)]
