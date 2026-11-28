"""The tag spend rollup (`treg-worker tagspend rollup`).

What these pin: that only settled rows of days closed for the grace are rolled up, once; that a
capped run resumes; that the recheck repairs a day a late row missed; and that a deleted team's
rows stay out.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from treg.application import tag_spend_rollup as rollup
from treg.domain.governance import teams
from treg.infra.db import reset_db, session_maker
from treg.models import Org, TagSpend, TagSpendDay, TagSpendRollupCursor

NOW = datetime(2026, 10, 20, 12)
MONTH = datetime(2026, 10, 1)


@pytest.fixture
async def orgs():
    await reset_db()
    async with session_maker() as db:
        made = [Org(name=f"t{i}", slug=uuid4().hex) for i in range(2)]
        db.add_all(made)
        await db.commit()
        return made[0].id, made[1].id


def _row(org_id: int, at: datetime, amount: int, *, val: str = "c1", settled: bool = True,
         hold: str | None = None, dim: str = "customer") -> TagSpend:
    return TagSpend(org_id=org_id, dim=dim, val=val, hold_id=hold or uuid4().hex,
                    amount_micro=amount, settled=settled, created_at=at)


async def _add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


async def _days(org_id: int) -> dict[str, tuple[int, int]]:
    async with session_maker() as db:
        rows = (await db.execute(select(TagSpendDay).where(TagSpendDay.org_id == org_id))).scalars().all()
    return {f"{r.day}/{r.val}": (r.amount_micro, r.calls) for r in rows}


async def _cursor() -> tuple[str, str] | None:
    async with session_maker() as db:
        state = await db.get(TagSpendRollupCursor, "tagspend")
        return None if state is None else (state.first_day, state.next_day)


async def test_only_settled_rows_of_days_closed_for_the_grace_are_rolled_up(orgs):
    org_id, _ = orgs
    await _add(_row(org_id, MONTH + timedelta(hours=1), 10),
               _row(org_id, MONTH + timedelta(hours=2), 99, settled=False),
               _row(org_id, MONTH + timedelta(days=1, hours=1), 20))
    # Just past midnight of the 3rd: the 2nd ended less than the grace ago.
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, minutes=30))
    assert got["rolled"] == ["2026-10-01"] and await _days(org_id) == {"2026-10-01/c1": (10, 1)}
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, hours=1, minutes=1))
    assert got["rolled"] == ["2026-10-02"]
    assert await _days(org_id) == {"2026-10-01/c1": (10, 1), "2026-10-02/c1": (20, 1)}
    # A re-run rolls nothing twice.
    again = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, hours=2))
    assert again["rolled"] == [] and await _days(org_id) == {"2026-10-01/c1": (10, 1), "2026-10-02/c1": (20, 1)}


async def test_a_capped_run_resumes_where_it_stopped(orgs):
    org_id, _ = orgs
    await _add(*[_row(org_id, MONTH + timedelta(days=d, hours=3), 1) for d in range(6)])
    first = await rollup.refresh(session_maker, now=MONTH + timedelta(days=6, hours=2), max_days=4)
    assert first["rolled"] == ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04"]
    assert first["caught_up"] is False and first["rechecked"] == []
    second = await rollup.refresh(session_maker, now=MONTH + timedelta(days=6, hours=2), max_days=4)
    assert second["rolled"] == ["2026-10-05", "2026-10-06"] and second["caught_up"] is True
    assert len(await _days(org_id)) == 6


async def test_the_recheck_replaces_a_day_a_late_row_missed(orgs, caplog):
    org_id, _ = orgs
    await _add(_row(org_id, MONTH + timedelta(hours=1), 10))
    await rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2))
    # A settled row stamped on the 1st that committed after the 1st was rolled up.
    await _add(_row(org_id, MONTH + timedelta(hours=23, minutes=59, seconds=59), 5))
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, hours=2))
    assert got["rechecked"] == [{"day": "2026-10-01", "org_id": org_id, "dim": "customer",
                                 "rolled": (10, 1), "recounted": (15, 2)}]
    assert "recheck differs" in caplog.text
    assert await _days(org_id) == {"2026-10-01/c1": (15, 2)}
    # Once a day.
    assert (await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, hours=3)))["rechecked"] == []


async def test_a_deleted_team_gets_no_rollup_rows_and_its_rows_go_with_it(orgs):
    org_id, other = orgs
    await _add(_row(org_id, MONTH + timedelta(hours=1), 10), _row(other, MONTH + timedelta(hours=1), 10))
    await rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2))
    assert await _days(other) == {"2026-10-01/c1": (10, 1)}
    async with session_maker() as db:
        await teams.cascade_delete_org(await db.get(Org, other), db)
        await db.commit()
    assert await _days(other) == {}
    # A deleted team's leftover tag row is not rolled up again.
    await _add(_row(other, MONTH + timedelta(days=1, hours=1), 10))
    await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, hours=2))
    assert await _days(other) == {} and "2026-10-02/c1" not in await _days(org_id)
