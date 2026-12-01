"""`domain.governance.trial_usage`: the trial allowance is one conditional upsert, exact under
concurrency."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from treg.domain.governance import trial_usage
from treg.infra.db import reset_db, session_maker
from treg.models import Org, TrialUsage
from treg.timeutil import utcnow_naive

DAY = "2026-11-30"


@pytest.fixture(autouse=True)
async def _fresh_db():
    await reset_db()
    async with session_maker() as db:
        db.add_all([Org(id=1, name="one", slug="trial-one"), Org(id=2, name="two", slug="trial-two")])
        await db.commit()


async def _take(org_id: int = 1, provider: str = "getleadsio", day: str = DAY,
                allowance: int = 5) -> bool:
    async with session_maker() as db:
        admitted = await trial_usage.take(db, org_id, provider, day, allowance)
        await db.commit()
        return admitted


async def _give_back(org_id: int = 1, provider: str = "getleadsio", day: str = DAY,
                     taken_at: datetime | None = None) -> None:
    async with session_maker() as db:
        await trial_usage.give_back(db, org_id, provider, day, taken_at=taken_at or utcnow_naive())
        await db.commit()


async def _used(org_id: int = 1, provider: str = "getleadsio", day: str = DAY) -> int:
    async with session_maker() as db:
        return await trial_usage.used(db, org_id, provider, day)


async def test_the_allowance_admits_exactly_that_many_and_a_refusal_counts_nothing():
    assert [await _take() for _ in range(7)] == [True] * 5 + [False] * 2
    assert await _used() == 5


async def test_concurrent_takes_never_exceed_the_allowance():
    results = await asyncio.gather(*(_take() for _ in range(14)))
    assert sum(results) == 5
    assert await _used() == 5


async def test_a_place_given_back_can_be_taken_again():
    for _ in range(5):
        assert await _take()
    await _give_back()
    assert await _used() == 4
    assert await _take()
    assert not await _take()


async def test_give_back_never_goes_below_zero_or_touches_another_day():
    await _give_back()
    assert await _used() == 0
    assert await _take(day="2026-11-29")
    await _give_back(day=DAY)
    assert await _used(day="2026-11-29") == 1


async def test_teams_providers_and_days_each_have_their_own_allowance():
    for _ in range(5):
        assert await _take(org_id=1)
    assert not await _take(org_id=1)
    assert await _take(org_id=2)
    assert await _take(org_id=1, provider="finnhub")
    assert await _take(org_id=1, day="2026-12-01")


async def test_a_zero_allowance_admits_nothing():
    assert not await _take(allowance=0)
    assert await _used() == 0


async def test_a_deleted_team_takes_no_place():
    async with session_maker() as db:
        await db.delete(await db.get(Org, 2))
        await db.commit()
    assert not await _take(org_id=2)
    assert await _used(org_id=2) == 0


async def test_a_late_return_never_reaches_a_later_team_given_the_same_id():
    """SQLite reuses the highest team id after a deletion: a return for the deleted team's place
    must not decrement the new team's counter."""
    taken_at = utcnow_naive() - timedelta(seconds=1)
    assert await _take(org_id=2)
    async with session_maker() as db:
        await db.delete(await db.get(Org, 2))
        await db.execute(TrialUsage.__table__.delete().where(TrialUsage.org_id == 2))
        db.add(Org(id=2, name="two again", slug="trial-two-again"))
        await db.commit()
    assert await _take(org_id=2)
    await _give_back(org_id=2, taken_at=taken_at)
    assert await _used(org_id=2) == 1
    await _give_back(org_id=2)
    assert await _used(org_id=2) == 0
