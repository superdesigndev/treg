"""A server whose clock is ahead stamps a day that has not come yet. Servers with the right clock must
take the counter back at their next movement, or the daily limits stay off until that date."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import case, select, update

from treg.config import get_settings
from treg.domain import money as ledger
from treg.domain.connections import end_users
from treg.domain.governance import usage
from treg.infra.db import reset_db, session_maker
from treg.models import CallRecord, EndUser, Membership, Org, User
from treg.timeutil import utcnow_naive

EP = "e.metered"


@pytest.fixture(autouse=True)
async def _database(monkeypatch):
    await reset_db()
    monkeypatch.setattr(get_settings(), "platform_margin", 0)


async def _team(slug: str) -> int:
    async with session_maker() as db:
        org = Org(name=slug, slug=slug)
        db.add(org)
        await db.flush()
        await ledger.grant(db, org.id, amount_micro=100_000)
        await db.commit()
        return org.id


async def _member(org_id: int, **fields) -> int:
    async with session_maker() as db:
        user = User(email="member@example.invalid")
        db.add(user)
        await db.flush()
        row = Membership(user_id=user.id, org_id=org_id, role="member", token_hash="t", **fields)
        db.add(row)
        await db.commit()
        return row.id


@pytest.mark.parametrize("days", [1, 30])
@pytest.mark.parametrize("movement", ["reserve", "settle", "release"])
async def test_the_next_movement_replaces_a_spend_day_that_has_not_come(days, movement):
    org_id = await _team("ahead")
    today = utcnow_naive().date()
    async with session_maker() as db:
        await ledger.reserve(db, org_id, EP, 100, call_id="open")
        await db.execute(update(Org).where(Org.id == org_id).values(
            spent_today_day=today + timedelta(days=days), spent_today_micro=7_000))
        await db.commit()
        if movement == "settle":
            await ledger.settle(db, "open", 130)
        elif movement == "release":
            await ledger.release(db, "open")
        await ledger.reserve(db, org_id, EP, 500)
    async with session_maker() as db:
        assert (await db.get(Org, org_id)).spent_today_day == today
        # What a hold taken before the reset returns still leaves the counter, as it always did.
        assert await ledger.spent_today(db, org_id) == {
            "reserve": 500, "settle": 530, "release": 400}[movement]


@pytest.mark.parametrize("days", [1, 30])
@pytest.mark.parametrize("model", [Membership, EndUser])
async def test_the_next_call_replaces_a_call_count_day_that_has_not_come(days, model):
    org_id = await _team("ahead")
    today = utcnow_naive().date()
    stamped = {"calls_today": 3, "calls_today_day": today + timedelta(days=days)}
    if model is Membership:
        row_id, take = await _member(org_id, **stamped), usage.take_daily_slot
    else:
        take = end_users.take_call_slot
        async with session_maker() as db:
            row = EndUser(org_id=org_id, external_id="customer", **stamped)
            db.add(row)
            await db.commit()
            row_id = row.id
    async with session_maker() as db:
        assert [await take(db, row_id, 2, today) for _ in range(3)] == [True, True, False]
        await db.commit()
        assert (await db.execute(select(model.calls_today, model.calls_today_day).where(
            model.id == row_id))).one() == (2, today)


def _always_the_writers_day(delta_micro, at):
    """The rule before a waiting statement could leave the counter alone: the last writer's day."""
    return {"spent_today_micro": case((Org.spent_today_day == at.date(),
                                       Org.spent_today_micro + delta_micro), else_=delta_micro),
            "spent_today_day": at.date()}


async def test_a_server_a_day_ahead_leaves_no_more_overspend_than_the_last_writers_day(monkeypatch):
    """The same movements from a right server and one a day ahead, under both rules."""
    ahead = [False]
    monkeypatch.setattr(ledger, "_now", lambda: utcnow_naive() + timedelta(days=int(ahead[0])))

    async def counted(slug: str) -> list[int]:
        """What a right server's cap check reads after each movement."""
        org_id, seen = await _team(slug), []
        async with session_maker() as db:
            for step, (is_ahead, kind, ref) in enumerate([
                    (False, "reserve", "a"), (False, "settle", "a"), (True, "reserve", "b"),
                    (False, "reserve", "c"), (False, "reserve", "d"), (True, "settle", "b"),
                    (True, "reserve", "e"), (False, "settle", "c"), (False, "release", "d"),
                    (False, "reserve", "f"), (False, "reserve", "g"), (False, "settle", "f")]):
                ahead[0], call_id = is_ahead, f"{slug}-{ref}"
                if kind == "reserve":
                    await ledger.reserve(db, org_id, EP, 1_000 + step, call_id=call_id)
                elif kind == "settle":
                    await ledger.settle(db, call_id, 900)
                else:
                    await ledger.release(db, call_id)
                ahead[0] = False
                seen.append(await ledger.spent_today(db, org_id))
        return seen

    now = await counted("now")
    monkeypatch.setattr(ledger, "_spent_today_values", _always_the_writers_day)
    assert now == await counted("before")
    assert now[-1] > 0


async def test_seeding_a_call_count_takes_the_count_and_its_day_from_one_instant(monkeypatch):
    org_id = await _team("seed")
    row_id = await _member(org_id)
    midnight = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0)
    async with session_maker() as db:
        for created_at in (midnight - timedelta(hours=1), midnight):
            db.add(CallRecord(org_id=org_id, user_email="member@example.invalid", tool_name="t",
                              method="GET", path="/x", status_code=200, created_at=created_at))
        await db.commit()
    reads = iter([midnight - timedelta(milliseconds=1)])
    monkeypatch.setattr(usage, "utcnow_naive",
                        lambda: next(reads, midnight + timedelta(milliseconds=1)))
    async with session_maker() as db:
        member = await db.get(Membership, row_id)
        await usage.seed_counter(db, member, "member@example.invalid")
        assert (member.calls_today, member.calls_today_day) == (
            2, midnight.date() - timedelta(days=1))
