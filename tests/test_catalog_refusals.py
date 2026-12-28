"""A provider's 429s on treg's shared key: which count, how they are limited, and that recording them
changes no published number (`stats.refusals`, `application.catalog_stats`, `catalog_refusals`).
"""

from __future__ import annotations

import asyncio
import json
from argparse import Namespace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, select, text

from conftest import seed_teams
from treg import worker
from treg.application import catalog_refusals, catalog_stats
from treg.domain.catalog import stats, store
from treg.domain.governance.teams import cascade_delete_org
from treg.infra.catalog_observations import PostgresEndpointObservationReader
from treg.infra.catalog_stat_dirty import mark_dirty
from treg.infra.db import session_maker
from treg.models import CallRecord, EndpointDayStat, EndpointRefusalHour, Org
from treg.timeutil import utcnow_naive

from test_org_delete_race_postgres import _waiting_on_a_lock

EP = "tikhub.tiktok.user.profile"
TODAY = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0)
NOON = TODAY - timedelta(hours=12)     # yesterday: whole, and outside the commit lag at any time of day
CAP = stats.REFUSAL_HOUR_CAP


def _day(at: datetime) -> str:
    return at.strftime("%Y-%m-%d")


async def _calls(org_id: int | None, n: int, *, at: datetime = NOON, endpoint_id: str = EP, **overrides) -> None:
    if org_id is not None:
        await seed_teams(org_id)
    values = dict(org_id=org_id, user_email="a@example.test", tool_name=endpoint_id, method="GET", path="/x",
                  endpoint_id=endpoint_id, status_code=429, credential_tier="platform", created_at=at)
    async with session_maker() as db:
        db.add_all(CallRecord(**{**values, **overrides}) for _ in range(n))
        await db.commit()


async def _fold(**options) -> None:
    assert (await catalog_stats.refresh(session_maker, **options))["caught_up"]


async def _recorded(at: datetime = NOON, endpoint_id: str = EP) -> tuple[int, int]:
    async with session_maker() as db:
        row = await db.get(EndpointDayStat, (endpoint_id, _day(at)))
    return (row.limited, row.limited_teams) if row else (0, 0)


async def _share(endpoint_id: str = EP, now: datetime | None = None) -> tuple[int, float]:
    async with session_maker() as db:
        rows = (await db.execute(select(EndpointDayStat).where(EndpointDayStat.endpoint_id == endpoint_id))).scalars()
        return stats.refusals([stats.RefusalDay(r.day, r.ok, r.bad, r.limited, r.limited_teams) for r in rows], now=now)


async def test_only_a_provider_429_on_tregs_key_counts(clients):
    await _calls(1, 2)
    await _calls(1, 5, credential_tier="credential")                    # the team's own key
    await _calls(1, 5, credential_tier="tool")
    await _calls(1, 5, refused_by="capacity")                           # treg refused before sending
    await _calls(1, 5, refused_by="cap", credential_tier=None)
    await _calls(1, 5, kind="async_poll")
    await _calls(1, 5, outcome="failed")                                # already a failure
    await _calls(1, 5, status_code=400)
    await _calls(None, 5)
    utility = next(ep["id"] for ep in store.load().endpoints if ep.get("kind") == "utility")
    await _calls(1, 5, endpoint_id=utility)
    await _fold()
    assert await _recorded() == (2, 1)
    assert await _recorded(endpoint_id=utility) == (0, 0)


async def test_one_teams_burst_is_capped_by_the_hour_and_never_counts_alone(clients):
    await _calls(9, 100, status_code=200)
    await _calls(1, 300)
    await _calls(1, 300, at=NOON + timedelta(hours=1))
    await _fold()
    assert await _recorded() == (2 * CAP, 1)
    assert await _share() == (0, 0.0)

    await _calls(2, 1)
    await _fold()
    assert await _recorded() == (2 * CAP + 1, 2), "two teams are still not enough"
    assert await _share() == (0, 0.0)

    await _calls(3, 1)
    await _fold()
    counted = 2 * CAP + 2
    assert await _recorded() == (counted, 3)
    assert await _share() == (counted, counted / (100 + counted))


async def test_a_day_below_the_team_floor_adds_nothing_to_a_day_above_it(clients):
    for team in (1, 2, 3):
        await _calls(team, 10)
    for team in (1, 2):
        await _calls(team, 10, at=NOON - timedelta(days=1))
    await _fold()
    assert await _recorded(NOON - timedelta(days=1)) == (20, 2)
    assert (await _share())[0] == 30


async def test_a_few_refusals_change_nothing(clients):
    await _calls(9, 5, status_code=200)
    for team, n in ((1, 6), (2, 6), (3, stats.MIN_REFUSALS - 13)):
        await _calls(team, n)
    await _fold()
    assert await _share() == (stats.MIN_REFUSALS - 1, 0.0)
    await _calls(3, 1)
    await _fold()
    assert await _share() == (stats.MIN_REFUSALS, stats.MIN_REFUSALS / (stats.MIN_REFUSALS + 5))


async def test_the_score_recovers_seven_days_after_the_refusals_stop(clients):
    for team in (1, 2, 3):
        await _calls(team, CAP)
    for back in range(3):
        await _calls(9, 20, status_code=200, at=NOON - timedelta(days=back))
    await _fold()
    last = NOON + timedelta(days=stats.REFUSAL_WINDOW_DAYS)
    assert (await _share(now=last))[1] > 0
    assert await _share(now=last + timedelta(days=1)) == (0, 0.0)


async def test_batches_and_a_day_repair_count_each_refusal_once(clients):
    for team in (1, 2, 3):
        await _calls(team, CAP + 5)
        await _calls(team, 3, status_code=200)
    await _fold(batch_rows=7)
    assert await _recorded() == (3 * CAP, 3)
    await _fold()
    assert await _recorded() == (3 * CAP, 3)

    async with session_maker() as db:
        await mark_dirty(db, [(EP, _day(NOON))])
        await db.commit()
    result = await catalog_stats.refresh(session_maker, now=utcnow_naive() + timedelta(seconds=1))
    assert result["repaired"] == 1
    assert await _recorded() == (3 * CAP, 3)


async def test_late_rows_join_their_day_and_never_lower_a_pruned_one(clients):
    old = NOON - timedelta(days=3)
    for team in (1, 2, 3):
        await _calls(team, 10, at=old)
    await _fold()
    assert await _recorded(old) == (30, 3)
    await _calls(1, 1, status_code=200)     # moves the watermark on, so the old day's rows are pruned
    await _fold()
    async with session_maker() as db:
        assert (await db.execute(select(EndpointRefusalHour).where(EndpointRefusalHour.day == _day(old)))).all() == []

    await _calls(1, 5, at=old)              # after the prune
    await _fold()
    assert await _recorded(old) == (30, 3)

    await _calls(1, CAP, at=old)            # more than the whole day had, from one team only
    await _calls(1, CAP, at=old + timedelta(hours=1))
    await _fold()
    assert await _recorded(old) == (2 * CAP, 3), "the day still counts"

    for team in (1, 2, 3):                  # yesterday, one run after another
        await _calls(team, 4)
        await _fold()
    assert await _recorded() == (12, 3)


async def test_a_deleted_team_leaves_no_rows(clients):
    for team in (1, 2, 3):
        await _calls(team, 5)
    async with session_maker() as db:       # gone before the fold reaches its calls
        await db.execute(delete(Org).where(Org.id == 3))
        await db.commit()
    await _fold()
    assert await _recorded() == (10, 2)
    async with session_maker() as db:
        await cascade_delete_org(await db.get(Org, 2), db)
        await db.commit()
        assert set((await db.execute(select(EndpointRefusalHour.org_id))).scalars()) == {1}
    await _calls(1, 10)
    await _fold()
    assert await _recorded() == (15, 2)


async def test_a_deletion_between_the_folds_two_locks_does_not_deadlock(clients, monkeypatch):
    async with session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("row locks need PostgreSQL")
    await _calls(1, 5)
    await _fold()                           # a committed row the deletion could lock first
    await _calls(1, 5)
    deletion: list[asyncio.Task] = []
    add = catalog_stats._add_refusals

    async def delete_team(pid: asyncio.Future) -> None:
        async with session_maker() as db:
            pid.set_result((await db.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            await cascade_delete_org(await db.get(Org, 1), db)
            await db.commit()

    async def add_while_the_deletion_waits(db, refused):
        pid = asyncio.get_running_loop().create_future()
        deletion.append(asyncio.create_task(delete_team(pid)))
        await _waiting_on_a_lock(await pid)     # for the team row this fold holds
        await add(db, refused)

    monkeypatch.setattr(catalog_stats, "_add_refusals", add_while_the_deletion_waits)
    async with asyncio.timeout(20):
        await _fold()
        await deletion[0]
    assert await _recorded() == (10, 1)
    async with session_maker() as db:
        assert (await db.execute(select(EndpointRefusalHour))).all() == []


async def test_recording_leaves_every_published_number_as_it_was(clients):
    await _calls(9, 30, status_code=200, duration_ms=100)
    for team in (1, 2, 3):
        await _calls(team, CAP)
    await _fold()
    assert (await _share())[1] > 0.5
    async with session_maker() as db:
        live = await stats.observed(db, [EP])
    published = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert published == live
    assert published[EP]["ok_rate"] == 1.0


@pytest.fixture
def two_tools(monkeypatch) -> tuple[str, str, str]:
    """A job with exactly two measured tools, the first one ahead only by its id."""
    cat = store.load()
    job = "test.refusals"
    ids = ("aaa.test.refusals", "bbb.test.refusals")
    rows = [{**cat.by_id[EP], "id": i, "capability": job} for i in ids]
    for row in rows:
        monkeypatch.setitem(cat.by_id, row["id"], row)
    cat.for_capability(job)                 # builds the index the next line extends
    monkeypatch.setitem(cat._capability_rows, job, rows)
    return job, *ids


async def test_the_comparison_names_the_tools_and_jobs_that_would_move(clients, two_tools, capsys):
    job, refused, steady = two_tools
    for endpoint_id in (refused, steady):
        await _calls(9, 100, endpoint_id=endpoint_id, status_code=200)
    for team in (1, 2, 3):
        await _calls(team, CAP, endpoint_id=refused)
    await _calls(1, CAP, endpoint_id=steady)            # one team only: does not count
    for team in (1, 2, 3):
        await _calls(team, 10)                          # EP has no decided call
    await _fold()

    tool, unscored, moved, summary = await catalog_refusals.compare(session_maker)
    assert tool == {"tool": refused, "score": [1.0, 0.625], "group": [0, 3], "refusals": 60, "refused_share": 0.375}
    assert unscored == {"tool": EP, "score": [None, None], "group": [2, 2], "refusals": 30, "refused_share": 1.0}
    assert (moved["job"], moved["tools"], moved["first"]) == (job, 2, [refused, steady])
    assert [(m["tool"], m["place"], m["score"]) for m in moved["moved"]] == [
        (steady, [2, 1], [1.0, 1.0]), (refused, [1, 2], [1.0, 0.625])]
    assert summary == {"tools_scored": 2, "tools_changed": 1, "tools_without_score": 1,
                       "tools_changed_group": 1, "jobs_reordered": 1,
                       "jobs_first_changed": 1, "refusal_days": 1}

    assert await worker._catalog_refusals(Namespace()) == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [tool, unscored, moved, summary]
