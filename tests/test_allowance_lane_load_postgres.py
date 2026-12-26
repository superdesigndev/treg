"""One team's queue folded beside the pass by several folds at once, under load.

A fold's time is the insert of its batch's journal: `ledgerentry`'s primary key and `call_id`
index are keyed by random ids, so on a large table the insert reads index pages a row at a time.
A trigger here gives every inserted entry that fixed cost (`_ROW_S`), so a fold is as
latency-bound as it is on a large ledger, and the test measures how fast one team settles with
one fold and with several, and whether several keep up with calls arriving faster than one can.
"""

from __future__ import annotations

import asyncio
import os
import time
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from treg.application import allowance_sweep
from treg.config import get_settings
from treg.domain import money as ledger
from treg.domain.money import allowance
from treg.infra.db import reset_db, session_maker
from treg.models import CallCharge, Hold, LedgerEntry, Org

pytestmark = pytest.mark.skipif(
    not os.environ.get("TREG_TEST_DB_URL"), reason="row locks need TREG_TEST_DB_URL (Postgres)")

GRANT = 1_000_000_000
COST = 10
_ROW_S = 0.002


@pytest.fixture
async def org_id(monkeypatch):
    await reset_db()
    get_settings().platform_margin = 0
    monkeypatch.setattr(get_settings(), "money_allowance_fold_journal_first", True)
    async with session_maker() as db:
        org = Org(id=int(uuid4().hex[:7], 16) + 1, name="lane", slug=uuid4().hex)
        db.add(org)
        await db.flush()
        await ledger.grant(db, org.id, amount_micro=GRANT)
        await db.commit()
        await allowance.refill_allowance_in_transaction(db, org.id, GRANT // 2)
        await db.commit()
        return org.id


@pytest.fixture
async def slow_journal():
    """Every `ledgerentry` row costs `_ROW_S` to insert, in the inserting transaction."""
    async with session_maker() as db:
        await db.execute(text(
            "CREATE OR REPLACE FUNCTION treg_test_slow_entry() RETURNS trigger AS $$ "
            f"BEGIN PERFORM pg_sleep({_ROW_S}); RETURN NEW; END $$ LANGUAGE plpgsql"))
        await db.execute(text(
            "CREATE TRIGGER treg_test_slow_entry BEFORE INSERT ON ledgerentry "
            "FOR EACH ROW EXECUTE FUNCTION treg_test_slow_entry()"))
        await db.commit()
    yield
    async with session_maker() as db:
        await db.execute(text("DROP TRIGGER IF EXISTS treg_test_slow_entry ON ledgerentry"))
        await db.execute(text("DROP FUNCTION IF EXISTS treg_test_slow_entry()"))
        await db.commit()


async def _queue(org_id: int, count: int, prefix: str) -> None:
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"{prefix}-{index}", org_id, "e.metered", COST,
                             reserved_micro=COST, epoch=None)
            for index in range(count)])
        await db.commit()


async def _queued(org_id: int) -> int:
    async with session_maker() as db:
        return (await db.execute(select(func.count()).select_from(CallCharge)
                                 .where(CallCharge.org_id == org_id))).scalar_one()


async def _settled(org_id: int) -> list[str]:
    async with session_maker() as db:
        return list((await db.execute(select(LedgerEntry.call_id).where(
            LedgerEntry.org_id == org_id, LedgerEntry.kind == "settle"))).scalars())


async def _books_balance(org_id: int) -> int:
    async with session_maker() as db:
        balance = await ledger.balance_of(db, org_id)
        blocks = sum(b.remaining_micro for b in await ledger.blocks_of(db, org_id))
        hold = await db.get(Hold, allowance.allowance_id(org_id))
        assert balance == blocks - hold.amount_micro, "balance = blocks - holds"
        assert await ledger.spent_today(db, org_id) == await ledger.spent_today_from_ledger(
            db, org_id)
    return blocks


async def _lane_rate(org_id: int, workers: int, monkeypatch, *, charges: int) -> float:
    """Charges settled per second by a lane of `workers` folds over a queue of `charges`."""
    monkeypatch.setattr(get_settings(), "money_allowance_fold_lane_workers", workers)
    await _queue(org_id, charges, f"w{workers}")
    began = time.monotonic()
    visit = await allowance_sweep._fold_behind(
        session_maker, org_id, None, first_visit=lambda: True, keep_going=lambda: True)
    seconds = time.monotonic() - began
    assert visit.drained and visit.calls == charges and await _queued(org_id) == 0
    return charges / seconds


async def test_several_folds_settle_one_team_several_times_as_fast_as_one(
        org_id, slow_journal, monkeypatch):
    one = await _lane_rate(org_id, 1, monkeypatch, charges=600)
    four = await _lane_rate(org_id, 4, monkeypatch, charges=1200)
    assert one < 1 / _ROW_S, "one fold is bound by its journal's insert"
    assert four > 2.5 * one, (one, four)
    settled = await _settled(org_id)
    assert len(settled) == len(set(settled)) == 1800
    assert await _books_balance(org_id) == GRANT - 1800 * COST


async def _under_calls(org_id: int, workers: int, monkeypatch, prefix: str) -> tuple[int, float]:
    """Calls queue `_PER_TICK` charges every `_TICK_S` while a lane of `workers` folds runs
    beside them, started again whenever it ends; returns the deepest queue the calls saw and
    their rate. Every charge is folded before it returns."""
    monkeypatch.setattr(get_settings(), "money_allowance_fold_lane_workers", workers)
    calling = asyncio.Event()
    calling.set()
    deepest = 0

    async def calls() -> None:
        nonlocal deepest
        for tick in range(_TICKS):
            await _queue(org_id, _PER_TICK, f"{prefix}-{tick}")
            deepest = max(deepest, await _queued(org_id))
            await asyncio.sleep(_TICK_S)
        calling.clear()

    async def lane() -> int:
        folded = 0
        while calling.is_set() or await _queued(org_id):
            visit = await allowance_sweep._fold_behind(
                session_maker, org_id, None, first_visit=lambda: True,
                keep_going=lambda: True)
            folded += visit.calls
            if not visit.calls:
                await asyncio.sleep(0.01)
        return folded

    began = time.monotonic()
    caller, folder = asyncio.create_task(calls()), asyncio.create_task(lane())
    await caller
    rate = _PER_TICK * _TICKS / (time.monotonic() - began)
    assert await asyncio.wait_for(folder, 60) == _PER_TICK * _TICKS
    assert await _queued(org_id) == 0
    return deepest, rate


_PER_TICK, _TICK_S, _TICKS = 30, 0.02, 75


async def test_several_folds_keep_up_with_calls_one_fold_cannot(org_id, slow_journal, monkeypatch):
    """Calls queue charges faster than one fold settles them. With one fold the queue grows for
    as long as they call; with four it stays at what the folds in flight hold. Every charge is
    settled once."""
    one_fold_per_s = 1 / _ROW_S
    alone, rate = await _under_calls(org_id, 1, monkeypatch, "one")
    assert rate > one_fold_per_s, "calls arrive faster than one fold can settle"
    beside, rate = await _under_calls(org_id, 4, monkeypatch, "four")
    assert rate > one_fold_per_s
    assert beside <= 6 * allowance_sweep._FOLD_BATCH and 2 * beside < alone, (beside, alone)
    total = 2 * _PER_TICK * _TICKS
    settled = await _settled(org_id)
    assert len(settled) == len(set(settled)) == total
    assert await _books_balance(org_id) == GRANT - total * COST
