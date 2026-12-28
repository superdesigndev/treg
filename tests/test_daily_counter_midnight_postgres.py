"""A movement that waits for a row lock past 00:00 UTC, on a real PostgreSQL.

The writer reads its clock before midnight and then waits; the transaction it waits for makes the new
day's first movement and commits. The new day's count must survive the writer, and the team's counter
must equal the journal for that day.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update

from treg.config import get_settings
from treg.domain import money as ledger
from treg.domain.connections import end_users
from treg.domain.governance import usage
from treg.domain.money import allowance
from treg.infra.db import reset_db, session_maker
from treg.models import CreditBlock, EndUser, Hold, Membership, Org, User
from treg.timeutil import utcnow_naive

EP = "e.metered"
GRANT = 10_000
NEW_DAY = 1_000  # what the transaction ahead commits to the new day


class Clock:
    """The money domain's clock. "After" is a moment of the real current day, which the row defaults
    are stamped with; "before" is the last instant of the day that ended."""

    def __init__(self):
        self.midnight = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0)
        self.before()

    def before(self):
        self.now = self.midnight - timedelta(milliseconds=1)

    def after(self):
        self.now = self.midnight + timedelta(milliseconds=1)

    def __call__(self):
        return self.now


@pytest.fixture
async def clock(monkeypatch):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires disposable PostgreSQL via TREG_TEST_DB_URL")
    await reset_db()
    clock = Clock()
    monkeypatch.setattr(get_settings(), "platform_margin", 0)
    monkeypatch.setattr(ledger, "_now", clock)
    monkeypatch.setattr(allowance, "_now", clock)
    return clock


async def _team(slug: str) -> int:
    async with session_maker() as db:
        org = Org(name=slug, slug=slug)
        db.add(org)
        await db.flush()
        await ledger.grant(db, org.id, amount_micro=GRANT)
        await db.commit()
        return org.id


@pytest.fixture
async def org_id(clock):
    """A team with two call holds and an allowance hold, all opened before midnight."""
    org_id = await _team("midnight")
    async with session_maker() as db:
        for call_id in ("a", "b"):
            await ledger.reserve(db, org_id, EP, 100, call_id=call_id)
        await allowance.refill_allowance_in_transaction(db, org_id, 500)
        await db.execute(update(Hold).values(created_at=clock.now))
        await db.commit()
    return org_id


async def _until_waiting(pid: int) -> None:
    async with asyncio.timeout(5), session_maker() as db:
        while not (await db.execute(
                text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid})).scalar_one():
            await asyncio.sleep(0.005)


async def _across_midnight(clock, lock, write, first_of_the_day) -> None:
    """`write` starts before midnight and waits for `lock`; `first_of_the_day` runs after midnight in
    the transaction that holds it."""
    async with session_maker() as ahead, session_maker() as db:
        await ahead.execute(lock)
        pid = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        async def run():
            await write(db)
            await db.commit()

        waiting = asyncio.create_task(run())
        await _until_waiting(pid)
        clock.after()
        await first_of_the_day(ahead)
        await ahead.commit()
        await asyncio.wait_for(waiting, 5)


async def _new_day_spend(ahead, org_id: int) -> None:
    await ledger.reserve_in_transaction(ahead, org_id, EP, NEW_DAY, call_id="new-day")


async def _agrees(org_id: int, clock) -> int:
    async with session_maker() as db:
        counter = await ledger.spent_today(db, org_id)
        assert counter == await ledger.spent_today_from_ledger(db, org_id)
        assert (await db.get(Org, org_id)).spent_today_day == clock.now.date()
        blocks = sum(block.remaining_micro for block in await ledger.blocks_of(db, org_id))
        holds = sum(hold.amount_micro for hold in await ledger.open_holds_of(db, org_id))
        assert await ledger.balance_of(db, org_id) == blocks - holds
    return counter


async def _reserve(db, org_id):
    await ledger.reserve_in_transaction(db, org_id, EP, 40, call_id="late")


async def _settle_under(db, org_id):
    await ledger.settle_in_transaction(db, "a", 70)


async def _settle_over(db, org_id):
    await ledger.settle_in_transaction(db, "a", 130)


async def _settle_to(db, org_id):
    await ledger.settle_to_in_transaction(db, "a", await _team("payee"), actual_micro=70)


async def _release(db, org_id):
    await ledger.release_in_transaction(db, "a", reason="upstream 503")


async def _batch(db, org_id):
    await ledger.close_holds_in_transaction(db, [
        ledger.HoldClose("a", settle=True, actual_micro=70), ledger.HoldClose("b", settle=False)])


async def _fold(db, org_id):
    await allowance.fold_charges_in_transaction(db, org_id)


async def _refill(db, org_id):
    await allowance.refill_allowance_in_transaction(db, org_id, 200)


async def _close_part(db, org_id):
    await allowance.close_allowance_in_transaction(db, org_id, reason="idle", release_micro=200)


async def _close_all(db, org_id):
    await allowance.close_allowance_in_transaction(db, org_id, reason="idle")


@pytest.mark.parametrize("write", [
    _reserve, _settle_under, _settle_over, _settle_to, _release, _batch, _fold, _refill, _close_part,
    _close_all])
async def test_a_movement_that_waits_past_midnight_leaves_the_new_day_alone(org_id, clock, write):
    if write is _fold:
        async with session_maker() as db:
            await allowance.record_charges(db, [
                allowance.Charge("queued", org_id, EP, 90, reserved_micro=60)])
            await db.commit()

    await _across_midnight(clock, select(Org.id).where(Org.id == org_id).with_for_update(),
                           lambda db: write(db, org_id), lambda ahead: _new_day_spend(ahead, org_id))
    assert await _agrees(org_id, clock) == NEW_DAY

    # What was opened before midnight and closes after it: only what it consumed is the new day's.
    async with session_maker() as db:
        consumed = sum([await ledger.settle(db, call_id, 30) for call_id in ("a", "b", "late")])
        await allowance.close_allowance_in_transaction(db, org_id, reason="idle")
        await db.commit()
    assert await _agrees(org_id, clock) == NEW_DAY + consumed


async def test_a_refill_taken_back_after_the_wait_leaves_the_new_day_alone(org_id, clock):
    """The queue owes the balance more than the debit left: the refill returns its own debit, which
    the new day's counter never held."""
    async with session_maker() as db:
        balance = await ledger.balance_of(db, org_id)
        await allowance.record_charges(db, [
            allowance.Charge("overrun", org_id, EP, balance - NEW_DAY - 100, reserved_micro=0)])
        await db.commit()

    async def refill(db):
        done = await allowance.refill_allowance_in_transaction(db, org_id, 200, fold_limit=0)
        assert done.added_micro == 0

    await _across_midnight(clock, select(Org.id).where(Org.id == org_id).with_for_update(),
                           refill, lambda ahead: _new_day_spend(ahead, org_id))
    assert await _agrees(org_id, clock) == NEW_DAY


async def test_a_settle_that_waits_for_the_blocks_past_midnight_agrees_with_its_entry(org_id, clock):
    """The entry is stamped before the wait, so the counter must place the amount on that day too."""
    await _across_midnight(
        clock, select(CreditBlock.id).where(CreditBlock.org_id == org_id).with_for_update(),
        lambda db: _settle_under(db, org_id), lambda ahead: _new_day_spend(ahead, org_id))
    assert await _agrees(org_id, clock) == NEW_DAY


@pytest.mark.parametrize("model", [Membership, EndUser])
async def test_a_call_counted_past_midnight_leaves_the_new_days_call_count_alone(clock, model):
    old_day, new_day = clock.midnight.date() - timedelta(days=1), clock.midnight.date()
    org_id = await _team("calls")
    async with session_maker() as db:
        user = User(email="member@example.invalid")
        db.add(user)
        await db.flush()
        row = (EndUser(org_id=org_id, external_id="customer") if model is EndUser else
               Membership(user_id=user.id, org_id=org_id, role="member", token_hash="t"))
        row.calls_today, row.calls_today_day = 3, old_day
        db.add(row)
        await db.commit()
        row_id = row.id
    take = end_users.take_call_slot if model is EndUser else usage.take_daily_slot

    async def late(db):
        assert await take(db, row_id, 5, old_day)

    async def first_of_the_day(ahead):
        for _ in range(4):
            assert await take(ahead, row_id, 5, new_day)

    await _across_midnight(clock, select(model.id).where(model.id == row_id).with_for_update(),
                           late, first_of_the_day)
    async with session_maker() as db:
        assert (await db.execute(select(model.calls_today, model.calls_today_day).where(
            model.id == row_id))).one() == (4, new_day)
