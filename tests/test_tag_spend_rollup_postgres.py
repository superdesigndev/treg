"""The tag spend rollup against real concurrent PostgreSQL transactions: the rollup and a team's
deletion take their locks in one order whichever comes first, and the rollup's lock on a team never
holds up a balance update.

Opt in with TREG_TEST_DB_URL naming a disposable local database.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update

from treg.application import tag_spend_rollup as rollup
from treg.domain.governance import teams
from treg.domain.money import tag_rollup
from treg.infra.db import reset_db, session_maker
from treg.models import Org, TagSpend, TagSpendDay

_LOCAL = {"127.0.0.1", "localhost", "::1"}
MONTH = datetime(2026, 10, 1)


@pytest.fixture
async def postgres():
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires a disposable PostgreSQL database (TREG_TEST_DB_URL)")
    assert engine.url.host in _LOCAL, "local databases only"
    await reset_db()


async def _team() -> int:
    async with session_maker() as db:
        org = Org(name="rollup", slug=f"rollup-{uuid4().hex}", balance_micro=1_000_000)
        db.add(org)
        await db.commit()
        return org.id


def _row(org_id: int, at: datetime, amount: int) -> TagSpend:
    return TagSpend(org_id=org_id, dim="customer", val="c1", hold_id=uuid4().hex,
                    amount_micro=amount, settled=True, created_at=at)


async def _rollup_rows(org_id: int) -> int:
    async with session_maker() as db:
        return (await db.execute(select(func.count()).select_from(TagSpendDay)
                                 .where(TagSpendDay.org_id == org_id))).scalar_one()


async def _pid(db) -> int:
    return (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _waiting_on_a_lock(pid: int) -> None:
    async with session_maker() as db:
        for _ in range(250):
            if (await db.execute(text(
                    "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid})).scalar():
                return
            await db.commit()
            await asyncio.sleep(0.02)
    raise AssertionError(f"backend {pid} never waited on a lock")


async def _rolled_team() -> int:
    org_id = await _team()
    async with session_maker() as db:
        await tag_rollup.replace_day(db, "2026-10-01", {(org_id, "customer", "c1"): (10, 1)})
        await db.commit()
    return org_id


async def _a_backend_waits_on_a_lock(*, besides: int) -> None:
    async with session_maker() as db:
        for _ in range(250):
            if (await db.execute(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND pid <> :pid"), {"pid": besides})).scalar():
                return
            await db.commit()
            await asyncio.sleep(0.02)
    raise AssertionError("the recheck never waited on the deletion's lock")


async def test_a_recheck_meeting_a_deletion_that_took_the_rollup_rows_first_does_not_deadlock(postgres):
    org_id = await _rolled_team()
    async with session_maker() as db:
        db.add(_row(org_id, MONTH + timedelta(hours=3), 15))  # differs from the rolled 10: replaced
        state = await tag_rollup.cursor(db, first_day="2026-10-01")
        state.next_day = "2026-10-02"
        db.add(state)
        await db.commit()
    deletion = session_maker()
    # The deletion's walk has deleted the team's rollup rows; the team row is still there.
    await deletion.execute(TagSpendDay.__table__.delete().where(TagSpendDay.org_id == org_id))
    pid = await _pid(deletion)
    recheck = asyncio.create_task(rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2)))
    await _a_backend_waits_on_a_lock(besides=pid)
    await deletion.execute(text("SET LOCAL lock_timeout = '5s'"))
    await deletion.execute(Org.__table__.delete().where(Org.id == org_id))
    await deletion.commit()
    await deletion.close()
    got = await asyncio.wait_for(recheck, 10)
    assert got["rechecked"][0]["recounted"] == (15, 1)
    assert await _rollup_rows(org_id) == 0


async def test_a_deletion_after_the_rollup_wrote_waits_for_it_and_leaves_no_row(postgres):
    org_id = await _rolled_team()
    writer = session_maker()
    await tag_rollup.replace_day(writer, "2026-10-01", {(org_id, "customer", "c1"): (20, 2)})

    # Its lock on the team row is FOR KEY SHARE: a balance update goes straight through.
    async with session_maker() as db:
        await db.execute(text("SET LOCAL lock_timeout = '1s'"))
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=Org.balance_micro - 1))
        await db.commit()

    async def delete_team() -> None:
        async with session_maker() as db:
            pid.set_result(await _pid(db))
            await teams.cascade_delete_org(await db.get(Org, org_id), db)
            await db.commit()

    pid: asyncio.Future = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(delete_team())
    await _waiting_on_a_lock(await pid)
    await writer.commit()
    await writer.close()
    await asyncio.wait_for(task, 10)
    async with session_maker() as db:
        assert await db.get(Org, org_id) is None
    assert await _rollup_rows(org_id) == 0
