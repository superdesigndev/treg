"""The trial counter against real concurrent PostgreSQL transactions: a team already at its
allowance is refused without waiting for the row, and a take waits for the row at most its lock
timeout.

Opt in with TREG_TEST_DB_URL naming a disposable local database.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from treg.domain.governance import trial_usage
from treg.infra.db import reset_db, session_maker
from treg.infra import team_guard
from treg.models import Org, TrialUsage

_LOCAL = {"127.0.0.1", "localhost", "::1"}
DAY = "2026-11-30"


@pytest.fixture
async def postgres():
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires a disposable PostgreSQL database (TREG_TEST_DB_URL)")
    assert engine.url.host in _LOCAL, "local databases only"
    await reset_db()
    async with session_maker() as db:
        db.add(Org(id=1, name="one", slug="trial-pg"))
        await db.commit()


async def _seed(used: int) -> None:
    async with session_maker() as db:
        db.add(TrialUsage(org_id=1, provider="getleadsio", day=DAY, used=used))
        await db.commit()


async def _lock_row(locked: asyncio.Event, release: asyncio.Event) -> None:
    async with session_maker() as db:
        await db.execute(text(
            "SELECT used FROM trialusage WHERE org_id = 1 AND provider = 'getleadsio' "
            "AND day = :day FOR UPDATE"), {"day": DAY})
        locked.set()
        await release.wait()
        await db.rollback()


async def test_a_team_at_its_allowance_is_refused_without_waiting_for_the_row(postgres):
    await _seed(5)
    locked, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_lock_row(locked, release))
    await locked.wait()
    try:
        async with session_maker() as db:
            started = time.monotonic()
            assert not await asyncio.wait_for(
                trial_usage.take(db, 1, "getleadsio", DAY, 5, lock_timeout_ms=5_000), 2)
            assert time.monotonic() - started < 1
            await db.rollback()
    finally:
        release.set()
        await holder


async def test_a_take_waits_for_the_row_at_most_its_lock_timeout(postgres):
    await _seed(1)
    locked, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_lock_row(locked, release))
    await locked.wait()
    try:
        async with session_maker() as db:
            started = time.monotonic()
            with pytest.raises(DBAPIError):
                await trial_usage.take(db, 1, "getleadsio", DAY, 5, lock_timeout_ms=100)
            assert time.monotonic() - started < 2
            await db.rollback()
    finally:
        release.set()
        await holder
    async with session_maker() as db:
        assert await trial_usage.used(db, 1, "getleadsio", DAY) == 1


async def _guard_free(org_id: int) -> bool:
    async with session_maker() as db:
        free = (await db.execute(text("SELECT pg_try_advisory_xact_lock(:ns, :id)"),
                                 {"ns": team_guard.TEAM_GUARD, "id": org_id})).scalar()
        await db.rollback()
        return bool(free)


async def test_a_take_and_a_return_hold_the_team_guard_until_they_commit(postgres):
    """So a deletion of the team, which takes the guard exclusive before its last sweep, waits
    for them and sweeps what they wrote."""
    for write in (lambda db: trial_usage.take(db, 1, "getleadsio", DAY, 5),
                  lambda db: trial_usage.give_back(db, 1, "getleadsio", DAY)):
        async with session_maker() as db:
            await write(db)
            assert not await _guard_free(1)
            await db.commit()
        assert await _guard_free(1)
