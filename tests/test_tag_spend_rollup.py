"""The tag spend rollup (`treg-worker tagspend rollup`) and the cap read that uses it.

What these pin: that the cap read (`tag_spent_since`) gives exactly what summing every tag row of the
window gives, whatever the rollup holds, including open holds from rolled days, queued allowance
charges and windows that start mid-day or before the rollup; that only settled rows of days that
ended the clock-skew allowance ago are rolled up, once, and none while an older transaction is
open; that the recheck repairs a day a stray row was stamped into; and that a reserve still refuses
at the cap across the day and month boundaries. The open-transaction wait itself, against real
concurrent transactions, is in test_tag_spend_rollup_postgres.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from treg.application import tag_spend_rollup as rollup
from treg.application.call import reserve as call_reserve
from treg.application.call.intake import CallMeta
from treg.application.call.types import ReservationFailed
from treg.domain import money as ledger
from treg.domain.governance import teams
from treg.domain.money import tag_rollup
from treg.infra.db import reset_db, session_maker
from treg.models import (
    CallCharge, Hold, Membership, Org, TagBudget, TagSpend, TagSpendDay, TagSpendRollupCursor, User,
)
from treg.domain.identity.access import Caller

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


async def _raw(org_id: int, since: datetime, val: str = "c1") -> int:
    """The cap read before the rollup: every tag row of the window plus queued charges."""
    async with session_maker() as db:
        rows = (await db.execute(select(func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
            TagSpend.org_id == org_id, TagSpend.dim == "customer", TagSpend.val == val,
            TagSpend.created_at >= since))).scalar_one()
        queued = (await db.execute(select(func.coalesce(func.sum(CallCharge.amount_micro), 0)).where(
            *ledger._queued_tag(org_id, "customer", val)))).scalar_one()
    return int(rows) + int(queued)


async def _spent(org_id: int, since: datetime, val: str = "c1") -> int:
    async with session_maker() as db:
        return await ledger.tag_spent_since(db, org_id, "customer", val, since)


async def _days(org_id: int) -> dict[str, tuple[int, int]]:
    async with session_maker() as db:
        rows = (await db.execute(select(TagSpendDay).where(TagSpendDay.org_id == org_id))).scalars().all()
    return {f"{r.day}/{r.val}": (r.amount_micro, r.calls) for r in rows}


async def _cursor() -> tuple[str, str] | None:
    async with session_maker() as db:
        state = await db.get(TagSpendRollupCursor, "tagspend")
        return None if state is None else (state.first_day, state.next_day)


async def _month_of_rows(org_id: int, other: int) -> None:
    """A month of a busy tag: settled spend every day, an open hold from an earlier day, a hold
    opened today, rows of other values and teams that must stay out, and a queued charge."""
    rows = []
    for day in range(1, 21):
        at = MONTH + timedelta(days=day - 1)
        rows += [_row(org_id, at + timedelta(hours=1), 100 * day),
                 _row(org_id, at + timedelta(hours=23, minutes=59), 7),
                 _row(org_id, at + timedelta(hours=5), 1_000, val="c2"),
                 _row(other, at + timedelta(hours=5), 50_000)]
    async with session_maker() as db:
        # An open hold from the 3rd: its row is not settled and must count at its estimate.
        db.add(Hold(id="h-old", org_id=org_id, amount_micro=900, created_at=MONTH + timedelta(days=2)))
        rows.append(_row(org_id, MONTH + timedelta(days=2, hours=3), 900, settled=False, hold="h-old"))
        # Another open hold from a rolled day, tagged with another key and another value too, and
        # the team's allowance hold, which has no tag rows of its own: only c1's row counts.
        db.add(Hold(id="h-two", org_id=org_id, amount_micro=60, created_at=MONTH + timedelta(days=5)))
        rows += [_row(org_id, MONTH + timedelta(days=5, hours=1), 60, settled=False, hold="h-two"),
                 _row(org_id, MONTH + timedelta(days=5, hours=1), 60, settled=False, hold="h-two",
                      dim="project")]
        db.add(Hold(id="h-two-c2", org_id=org_id, amount_micro=80, created_at=MONTH + timedelta(days=5)))
        rows.append(_row(org_id, MONTH + timedelta(days=5, hours=1), 80, val="c2", settled=False,
                         hold="h-two-c2"))
        db.add(Hold(id="allowance", org_id=org_id, amount_micro=5_000, allowance=True,
                    created_at=MONTH - timedelta(days=3)))
        db.add(Hold(id="h-today", org_id=org_id, amount_micro=40, created_at=NOW))
        rows.append(_row(org_id, NOW, 40, settled=False, hold="h-today"))
        # A queued allowance charge for the tag, its rows still to be written by the fold.
        db.add(CallCharge(call_id="q1", org_id=org_id, amount_micro=333, endpoint_id="e",
                          meta={"tags": {"customer": "c1"}}))
        db.add_all(rows)
        await db.commit()


SINCES = [MONTH, MONTH + timedelta(days=4), MONTH + timedelta(days=2, hours=6), NOW.replace(hour=0),
          MONTH - timedelta(days=30), NOW - timedelta(hours=1), datetime(2000, 1, 1)]


async def test_the_cap_read_equals_the_whole_sum_whatever_the_rollup_holds(orgs):
    org_id, other = orgs
    await _month_of_rows(org_id, other)
    expected = {since: await _raw(org_id, since) for since in SINCES}
    # Nothing rolled up yet, part of the month, all of it.
    assert {since: await _spent(org_id, since) for since in SINCES} == expected
    await rollup.refresh(session_maker, now=MONTH + timedelta(days=9, hours=2), max_days=40)
    assert await _cursor() == ("2026-10-01", "2026-10-10")
    assert {since: await _spent(org_id, since) for since in SINCES} == expected
    await rollup.refresh(session_maker, now=NOW, max_days=40)
    assert await _cursor() == ("2026-10-01", "2026-10-20")
    assert {since: await _spent(org_id, since) for since in SINCES} == expected
    assert {since: await _spent(org_id, since, "c2") for since in SINCES} == {
        since: await _raw(org_id, since, "c2") for since in SINCES}
    # The open hold from a rolled day is what the cap counts until it settles.
    assert await _spent(org_id, MONTH) == await _raw(org_id, MONTH) and "2026-10-03/c1" in await _days(org_id)
    assert (await _days(org_id))["2026-10-03/c1"] == (300 + 7, 2)


async def test_settling_or_releasing_an_old_hold_moves_its_money_out_of_the_rolled_days(orgs):
    org_id, other = orgs
    await _month_of_rows(org_id, other)
    await rollup.refresh(session_maker, now=NOW, max_days=40)
    before = await _spent(org_id, MONTH)
    async with session_maker() as db:
        await db.execute(update(TagSpend).where(TagSpend.hold_id == "h-old").values(
            amount_micro=600, settled=True, created_at=NOW))
        await db.execute(Hold.__table__.delete().where(Hold.id == "h-old"))
        await db.commit()
    assert await _spent(org_id, MONTH) == before - 300 == await _raw(org_id, MONTH)
    async with session_maker() as db:
        await db.execute(TagSpend.__table__.delete().where(TagSpend.hold_id == "h-today"))
        await db.execute(Hold.__table__.delete().where(Hold.id == "h-today"))
        await db.commit()
    assert await _spent(org_id, MONTH) == before - 340 == await _raw(org_id, MONTH)


async def test_only_settled_rows_of_days_ended_the_skew_ago_are_rolled_up(orgs):
    org_id, _ = orgs
    await _add(_row(org_id, MONTH + timedelta(hours=1), 10),
               _row(org_id, MONTH + timedelta(hours=2), 99, settled=False),
               _row(org_id, MONTH + timedelta(days=1, hours=1), 20))
    # Just past midnight of the 3rd: the 2nd ended less than the clock-skew allowance ago.
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, minutes=5))
    assert got["rolled"] == ["2026-10-01"] and await _days(org_id) == {"2026-10-01/c1": (10, 1)}
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, minutes=11))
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


async def test_nothing_is_rolled_while_an_older_transaction_is_open(orgs, monkeypatch):
    org_id, _ = orgs
    await _add(_row(org_id, MONTH + timedelta(hours=1), 10))
    calls = []

    async def still_open(session_factory, t0, *, wait_s):
        calls.append(wait_s)
        return 2
    monkeypatch.setattr(rollup, "open_writers", still_open)
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=3), wait_s=0.1)
    assert got["waiting"] == 2 and got["rolled"] == [] and calls == [0.1]
    assert await _cursor() == ("2026-10-01", "2026-10-01") and await _days(org_id) == {}
    assert await _spent(org_id, MONTH) == 10
    # Nothing to roll: no wait at all.
    calls.clear()
    await rollup.refresh(session_maker, now=MONTH + timedelta(minutes=30))
    assert calls == []


async def test_the_cron_hosts_clock_past_midnight_never_closes_the_databases_today(orgs, monkeypatch):
    """The closed-day cutoff comes from the database's clock, the one the open-transaction wait reads:
    a cron host running ahead past midnight never rolls up a day a slower writer still stamps into."""
    org_id, _ = orgs
    db_now = await rollup.database_now(session_maker)
    today = tag_rollup.day_str(db_now - rollup.SKEW)
    async with session_maker() as db:
        state = await tag_rollup.cursor(db, first_day=today)
        state.next_day = today
        db.add(state)
        await db.commit()
    ahead = tag_rollup.day_start(today) + timedelta(days=1, minutes=11)
    monkeypatch.setattr(rollup, "utcnow_naive", lambda: ahead)
    got = await rollup.refresh(session_maker, wait_s=0)
    assert got["rolled"] == [] and got["next_day"] == today
    # A writer whose clock is behind stamps late into the database's today, after the run.
    late = tag_rollup.day_start(today) + timedelta(hours=23, minutes=57)
    await _add(_row(org_id, late, 7))
    assert await _spent(org_id, tag_rollup.day_start(today)) == 7


async def test_the_recheck_replaces_a_day_a_stray_row_was_stamped_into(orgs, caplog):
    """A row stamped into a day that had ended breaks the stamping rule the rollup rests on; the
    recheck is the net that repairs the day if one ever does."""
    org_id, _ = orgs
    await _add(_row(org_id, MONTH + timedelta(hours=1), 10))
    await rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2))
    await _add(_row(org_id, MONTH + timedelta(hours=23, minutes=59, seconds=59), 5))
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=2, hours=2))
    assert got["rechecked"] == [{"day": "2026-10-01", "org_id": org_id, "dim": "customer",
                                 "rolled": (10, 1), "recounted": (15, 2)}]
    assert "recheck differs" in caplog.text
    assert await _spent(org_id, MONTH) == 15 == await _raw(org_id, MONTH)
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


# ---- the cap at the reserve ---------------------------------------------------------------------
async def _caller(org_id: int) -> Caller:
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        user = User(email=f"{uuid4().hex}@example.invalid")
        db.add(user)
        await db.flush()
        membership = Membership(user_id=user.id, org_id=org_id, role="owner", token_hash=uuid4().hex)
        db.add(membership)
        await db.commit()
        for row in (org, user, membership):
            await db.refresh(row)
            db.expunge(row)
        return Caller(membership, user, org, None)


async def _check(caller: Caller, add: int) -> dict | None:
    async with session_maker() as db:
        try:
            await call_reserve._enforce_tag_budgets(caller, CallMeta(tags={"customer": "c1"}), db,
                                                    add_micro=add)
        except ReservationFailed as exc:
            return exc.detail
    return None


async def _budget(org_id: int, **caps) -> None:
    async with session_maker() as db:
        await db.execute(TagBudget.__table__.delete().where(TagBudget.org_id == org_id))
        db.add(TagBudget(org_id=org_id, dim="customer", val="c1", auto=False, **caps))
        await db.commit()


async def _clock(monkeypatch, today: datetime) -> None:
    monkeypatch.setattr(call_reserve, "_day_start_utc", lambda: today.replace(hour=0, minute=0))
    monkeypatch.setattr(call_reserve, "_month_start_utc", lambda: today.replace(day=1, hour=0, minute=0))


async def test_the_monthly_cap_refuses_on_rolled_days_open_holds_and_queued_charges(orgs, monkeypatch):
    """Just past midnight of the 20th: the 1st to the 18th are rolled up, the 19th ended less than
    the clock-skew allowance ago and is read from the tag rows."""
    org_id, other = orgs
    today = datetime(2026, 10, 20, 0, 5)
    await _clock(monkeypatch, today)
    await _month_of_rows(org_id, other)
    assert (await rollup.refresh(session_maker, now=today))["next_day"] == "2026-10-19"
    spent = await _raw(org_id, MONTH)
    assert spent == await _spent(org_id, MONTH)
    await _budget(org_id, monthly_cap_micro=spent + 100)
    caller = await _caller(org_id)
    assert await _check(caller, 100) is None
    refused = await _check(caller, 101)
    assert refused["error"] == "tag_spend_cap_reached" and refused["period"] == "month"
    assert refused["spent_micro"] == spent
    # The queued charge and the open hold from a rolled day are part of what refused.
    async with session_maker() as db:
        await db.execute(CallCharge.__table__.delete().where(CallCharge.call_id == "q1"))
        await db.commit()
    assert await _check(caller, 100 + 333) is None
    assert (await _check(caller, 101 + 333))["spent_micro"] == spent - 333
    async with session_maker() as db:  # the old hold is released
        await db.execute(TagSpend.__table__.delete().where(TagSpend.hold_id == "h-old"))
        await db.execute(Hold.__table__.delete().where(Hold.id == "h-old"))
        await db.commit()
    assert await _check(caller, 100 + 333 + 900) is None
    assert (await _check(caller, 101 + 333 + 900))["spent_micro"] == spent - 333 - 900


async def test_a_new_month_starts_from_zero_but_still_counts_queued_charges(orgs, monkeypatch):
    org_id, other = orgs
    today = datetime(2026, 11, 1, 2)
    await _clock(monkeypatch, today)
    await _month_of_rows(org_id, other)
    await rollup.refresh(session_maker, now=NOW)  # the first run, in October
    await rollup.refresh(session_maker, now=today)
    assert await _cursor() == ("2026-10-01", "2026-11-01")
    november = today.replace(hour=0)
    assert await _spent(org_id, november) == await _raw(org_id, november) == 333
    await _budget(org_id, monthly_cap_micro=333)
    caller = await _caller(org_id)
    refused = await _check(caller, 1)
    assert refused["period"] == "month" and refused["spent_micro"] == 333


async def test_the_daily_cap_reads_today_from_the_tag_rows(orgs, monkeypatch):
    org_id, other = orgs
    today = NOW.replace(hour=0)
    await _clock(monkeypatch, NOW)
    await _month_of_rows(org_id, other)
    await rollup.refresh(session_maker, now=NOW)
    spent_today = await _raw(org_id, today)
    assert spent_today == await _spent(org_id, today) == 2_000 + 7 + 40 + 333
    await _budget(org_id, daily_cap_micro=spent_today)
    refused = await _check(await _caller(org_id), 1)
    assert refused["period"] == "day" and refused["spent_micro"] == spent_today
