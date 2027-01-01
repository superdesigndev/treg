"""What a money transaction and a single read send around their work, on a real PostgreSQL."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from asyncpg.transaction import Transaction
from sqlalchemy import select, text, update

from conftest import statements_seen
from treg import archive
from treg.application.call import allowance as runtime
from treg.application.call import reserve as call_reserve
from treg.domain import money as ledger
from treg.domain.money import allowance
from treg.infra import money_session as money_session_module
from treg.infra.db import read_session, reset_db, session_maker
from treg.infra.money_session import money_session
from treg.models import CallCharge, Hold, Org


@pytest.fixture
async def org_id(monkeypatch):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await reset_db()
    async with session_maker() as db:
        org = Org(name="trips", slug="trips")
        db.add(org)
        await db.flush()
        await ledger.grant(db, org.id, amount_micro=100_000)
        await db.commit()
        return org.id


@contextlib.contextmanager
def transactions_opened(monkeypatch):
    opened, start = [], Transaction.start

    async def counted(self):
        opened.append(1)
        await start(self)

    with monkeypatch.context() as patch:
        patch.setattr(Transaction, "start", counted)
        # The test of a connection at checkout is a transaction of its own.
        patch.setattr(session_maker.kw["bind"].sync_engine.pool, "_pre_ping", False)
        yield opened


async def test_a_money_transaction_sets_both_bounds_in_one_statement(org_id):
    async with money_session(session_maker()) as db:
        with statements_seen() as seen:
            for _ in range(2):
                assert (await db.execute(text(
                    "SELECT current_setting('idle_in_transaction_session_timeout'),"
                    " current_setting('statement_timeout')"))).one() == (
                        money_session_module.IDLE_IN_TRANSACTION_TIMEOUT,
                        money_session_module.STATEMENT_TIMEOUT)
                await db.rollback()
    assert len(seen) == 4 and seen[0] == seen[2] and seen[0].count("set_config(") == 2
    async with session_maker() as db:      # neither outlives its transaction
        assert (await db.execute(text(
            "SELECT current_setting('idle_in_transaction_session_timeout'),"
            " current_setting('statement_timeout')"))).one() == ("0", "0")


async def _hold(org_id: int) -> int | None:
    async with session_maker() as db:
        filled = await allowance.refill_allowance_in_transaction(db, org_id, 5_000)
        await db.commit()
        return filled.epoch


@pytest.mark.parametrize("hold", ["none", "its own", "another"])
@pytest.mark.parametrize("team", ["there", "deleted"])
async def test_the_charge_writers_one_read_answers_what_its_two_reads_did(org_id, hold, team):
    epoch = None if hold == "none" else await _hold(org_id)
    asked = org_id
    if team == "deleted":
        asked = org_id + 1_000
        if epoch is not None:
            async with session_maker() as db:     # a hold left without its team
                await db.execute(update(Hold).where(Hold.id == allowance.allowance_id(org_id)).values(
                    id=allowance.allowance_id(asked), org_id=asked))
                await db.commit()
    async with session_maker() as db:
        behind = (await allowance.holds_behind(db, [asked])).get(asked)
        there = await allowance.team_exists(db, asked)
        await db.rollback()
        assert await allowance.team_and_hold_behind(db, asked) == (there, behind) == (
            team == "there", epoch)
        await db.rollback()

    named = epoch if hold != "another" else epoch + 1
    charge = allowance.Charge("c", asked, "e", 700, {"provider": "p"}, 1_000, named)
    with statements_seen() as seen:
        owed = await runtime._ChargeWriter._write_team(asked, [(charge, None)], False)
    async with session_maker() as db:
        rows = (await db.execute(select(CallCharge.call_id, CallCharge.amount_micro))).all()
    if team == "deleted":
        assert (owed, rows, len(seen)) == (False, [], 3)
    else:
        assert owed is (hold == "another")
        assert [tuple(row) for row in rows] == [("c", 700)] and len(seen) == 4, seen


async def test_a_charge_written_behind_a_teams_deletion_reads_after_it(org_id):
    """The guard and the read stay two statements: one that waited reads from before the wait."""
    epoch = await _hold(org_id)
    async with session_maker() as deletion:
        await allowance.close_allowance_in_transaction(deletion, org_id, reason="deleted")
        await deletion.execute(text("DELETE FROM ledgerentry"))
        await deletion.execute(text("DELETE FROM creditblock"))
        await deletion.execute(text("DELETE FROM org"))
        writing = asyncio.create_task(runtime._ChargeWriter._write_team(
            org_id, [(allowance.Charge("late", org_id, "e", 700, None, 1_000, epoch), None)], False))
        await asyncio.sleep(0.3)
        assert not writing.done()
        await deletion.commit()
    assert await writing is False
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge.call_id))).all() == []


async def test_a_read_session_opens_no_transaction_and_leaves_none(org_id, monkeypatch):
    with transactions_opened(monkeypatch) as opened:
        async with read_session() as db:
            org = await db.get(Org, org_id)
            async with session_maker() as writer:
                await writer.execute(update(Org).where(Org.id == org_id).values(name="renamed"))
                await writer.commit()
            assert (await db.execute(select(Org.name).where(Org.id == org_id))).scalar_one() == "renamed"
        assert org.slug == "trips" and len(opened) == 1, "only the writer's"
        # The connection goes back to the pool in its usual mode.
        async with session_maker() as db:
            await db.execute(update(Org).where(Org.id == org_id).values(name="undone"))
            await db.rollback()
            assert (await db.get(Org, org_id)).name == "renamed"


async def test_the_request_paths_single_reads_open_no_transaction(org_id, monkeypatch):
    seen = []
    monkeypatch.setattr(call_reserve.billing, "maybe_schedule_autotopup", seen.append)
    with transactions_opened(monkeypatch) as opened:
        await call_reserve._schedule_autotopup_after(org_id)
        assert await call_reserve._committed_today(org_id) == 0
        assert await archive._lookup_key(
            "missing", entry={}, endpoint_id="e", result_aware=False, wanted=None, org_id=org_id,
            price_repeat=True, diagnostics=None) == "key_missing"
    assert [org.id for org in seen] == [org_id] and seen[0].balance_micro == 100_000
    assert opened == []
