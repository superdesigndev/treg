"""`application.call.trial`: a cancelled caller can neither lose a place its take committed nor
return one twice."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from treg.application.call import trial
from treg.domain.governance import trial_usage
from treg.infra.db import reset_db, session_maker
from treg.models import Org
from treg.timeutil import utcnow_naive


@pytest.fixture(autouse=True)
async def _fresh_db(monkeypatch):
    await reset_db()
    async with session_maker() as db:
        db.add(Org(id=1, name="one", slug="trial-place"))
        await db.commit()
    monkeypatch.setattr(trial, "_allowance", lambda mk: 5)


def _call():
    return (SimpleNamespace(provider="finnhub", endpoint_id="finnhub.quote", trial_place=None),
            SimpleNamespace(org_id=1))


async def _used() -> int:
    async with session_maker() as db:
        return await trial_usage.used(db, 1, "finnhub", utcnow_naive().date().isoformat())


async def _drain() -> None:
    while trial._detached:
        await asyncio.gather(*trial._detached, return_exceptions=True)


def _slowed(monkeypatch, name: str, entered: asyncio.Event) -> None:
    real = getattr(trial_usage, name)

    async def slow(*args, **kwargs):
        entered.set()
        await asyncio.sleep(0.05)
        return await real(*args, **kwargs)

    monkeypatch.setattr(trial_usage, name, slow)


async def test_a_take_cancelled_after_its_commit_landed_returns_the_place(monkeypatch):
    """The commit reached the database but the caller was cancelled before hearing so."""
    from sqlalchemy.ext.asyncio import AsyncSession

    committed, answer = asyncio.Event(), asyncio.Event()
    real_commit = AsyncSession.commit

    async def commit_then_stall(self):
        await real_commit(self)
        if not committed.is_set():                        # the take's commit: its answer waits
            committed.set()
            await answer.wait()

    monkeypatch.setattr(AsyncSession, "commit", commit_then_stall)
    mk, caller = _call()
    caller_task = asyncio.create_task(trial.take_place(mk, caller))
    await committed.wait()
    assert await _used() == 1
    caller_task.cancel()
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await caller_task
    await _drain()
    assert mk.trial_place is None
    assert await _used() == 0


async def test_a_return_cancelled_midway_still_lands_exactly_once(monkeypatch):
    mk, caller = _call()
    await trial.take_place(mk, caller)
    assert await _used() == 1
    entered = asyncio.Event()
    _slowed(monkeypatch, "give_back", entered)
    finisher = asyncio.create_task(trial.finish_place(mk, keep=False))
    await entered.wait()
    finisher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finisher
    await trial.finish_place(mk, keep=False)  # the cancel path runs it again: a no-op
    await _drain()
    assert await _used() == 0
    assert await trial.take_place(mk, caller) is None and await _used() == 1


async def test_a_return_waits_for_its_turn_before_it_checks_out_a_connection(monkeypatch):
    """Returns queue in memory behind the team's one turn, like takes, but never give up: an
    accepted return lands once its turn comes."""
    mk, caller = _call()
    await trial.take_place(mk, caller)
    checkouts = []
    real_maker = trial.session_maker
    monkeypatch.setattr(trial, "session_maker", lambda: checkouts.append(1) or real_maker())
    async with trial._turn(1, "finnhub", wait_s=None):
        finisher = asyncio.create_task(trial.finish_place(mk, keep=False))
        await asyncio.sleep(0.05)
        assert not finisher.done() and checkouts == []
    await finisher
    assert checkouts == [1]
    assert await _used() == 0
