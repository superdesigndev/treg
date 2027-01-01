"""Closes in one statement beside closes in several, the reaper, top-ups, refunds, queued charges,
refills, payments to a maker and a team's deletion: every sum holds the whole time and every hold is
closed once. Nothing deadlocks except with the deletion, whose walk has an order of its own."""

from __future__ import annotations

import random

import pytest

import money_race
from treg.application.call import settle as call_settle
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker


@pytest.mark.parametrize("share, delete", [(1.0, False), (0.5, False), (0.5, True)],
                         ids=["one-statement", "beside-the-old-form", "with-a-team-deleted"])
async def test_every_sum_holds_with_all_money_writers_at_once(monkeypatch, share, delete):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await reset_db()
    monkeypatch.setattr(get_settings(), "platform_margin", 0)
    rng = random.Random(1)
    monkeypatch.setattr(call_settle, "_closes_alone", lambda: rng.random() < share)
    orgs = [await money_race.open_team(f"race-{n}", (90_000, 60_000, 40_000)) for n in range(4)]
    seen = await money_race.race(orgs, name="p", seed=0, workers=10, loops=30, delete=delete)
    assert seen["reserved"] > 100 and seen["reaped"] and seen["refilled"] and seen["queued"]
    errors = [what for what in seen if what.startswith("error")]
    assert all(delete and what.endswith("40P01") for what in errors), seen
    assert await money_race.verdict(orgs) == {}
