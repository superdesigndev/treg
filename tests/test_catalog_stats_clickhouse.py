"""`treg-worker catalog stats` counting in ClickHouse (docs/context/architecture/catalog.md, "Observations").

The tests that need a real one skip without TREG_TEST_CLICKHOUSE_URL, like those of old calls."""
from __future__ import annotations

import itertools
import json
import os
import random
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from conftest import seed_teams
from test_old_calls import ADMIN, TABLE, _admin, needs_clickhouse
from treg.application import catalog_stats, catalog_stats_clickhouse
from treg.config import Settings, get_settings
from treg.domain.catalog import stats
from treg.infra import clickhouse
from treg.infra.catalog_observations import PostgresEndpointObservationReader
from treg.infra.catalog_stat_dirty import mark_dirty
from treg.infra.db import session_maker
from treg.models import (CallRecord, EndpointDayStat, EndpointRefusalHour, EndpointStatCursor, EndpointStatDirty,
                         RoutedCostDay)
from treg.timeutil import utcnow_naive

EP = "tikhub.tiktok.user.profile"
FINDER = "tomba.people.email.find"
ASYNC = "wiza.people.email.find"
ROUTED = "treg.people.email.find"
COLUMNS = ("id", "org_id", "status_code", "created_at", "kind", "endpoint_id", "credential_tier",
           "cost_observed_micro", "cost_charged_micro", "duration_ms", "refused_by", "hit", "outcome", "verdict",
           "route_cost_hit", "call_ref", "routed_fallback")
_databases = itertools.count()


@pytest.fixture(scope="module")
def login():
    name, url = f"catalogstats_{os.getpid()}_{next(_databases)}", urlsplit(ADMIN)
    _admin(f"CREATE DATABASE {name}")
    _admin(TABLE.replace("_loaded_at DateTime64", "hit Nullable(UInt8), outcome Nullable(String), "
                         "verdict Nullable(String), routed_fallback Nullable(Bool), _loaded_at DateTime64", 1), name)
    _admin(f"CREATE USER {name} IDENTIFIED BY 'reader' DEFAULT DATABASE {name} SETTINGS readonly = 2")
    _admin(f"GRANT SELECT({', '.join(COLUMNS)}) ON {name}.callrecord TO {name}")
    yield name, f"{url.scheme}://{url.hostname}:{url.port}"
    _admin(f"DROP USER {name}")
    _admin(f"DROP DATABASE {name}")


@pytest.fixture
async def ch(clients, login, monkeypatch):
    name, url = login
    _admin("TRUNCATE TABLE callrecord", name)
    for key, value in {"old_calls_url": url, "old_calls_user": name, "old_calls_password": "reader",
                       "old_calls_after_days": 2}.items():
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(catalog_stats_clickhouse, "SLICE", timedelta(hours=12))   # a first run reads 31 days
    await seed_teams(1, 2, 3)
    return name


def _source(monkeypatch, source: str) -> None:
    monkeypatch.setattr(get_settings(), "catalog_stats_source", source)


async def _store(*rows: dict) -> None:
    async with session_maker() as db:
        for row in sorted(rows, key=lambda row: row["created_at"]):
            db.add(CallRecord(**{"org_id": 1, "user_email": "a@b.c", "tool_name": "x", "method": "GET", "path": "/x",
                                 "status_code": 200, "duration_ms": 100, "endpoint_id": EP, **row}))
            await db.flush()
        await db.commit()


async def _copy(database: str) -> None:
    """Every call in two copies, an outdated one stored last."""
    async with session_maker() as db:
        rows = [{c: getattr(call, c) for c in COLUMNS} for call in (await db.execute(select(CallRecord))).scalars()]
    for loaded, change in (("2026-01-02 00:00:00", {}),
                           ("2026-01-01 00:00:00", {"status_code": 500, "hit": None, "cost_charged_micro": 9})):
        _admin(f"INSERT INTO callrecord ({', '.join(COLUMNS)}, _loaded_at) FORMAT JSONEachRow", database, "\n".join(
            json.dumps({**row, "org_id": row["org_id"] or 0, **change, "created_at": str(row["created_at"]),
                        "_loaded_at": loaded}) for row in rows))


async def _stored() -> tuple[dict, dict]:
    async with session_maker() as db:
        days = {(d.endpoint_id, d.day): (d.n, d.ok, d.bad, d.last_ok_at, d.hits, d.hit_decided, d.paid_hits,
                                         d.free_misses, d.latency_seen, sorted(d.latency_sample), d.verdicts or {},
                                         d.fallback_ok, d.fallback_bad, d.limited, d.limited_teams)
                for d in (await db.execute(select(EndpointDayStat))).scalars()}
        costs = {(c.endpoint_id, c.day, c.org_id): (c.calls, c.hits, c.charged_micro)
                 for c in (await db.execute(select(RoutedCostDay))).scalars()}
    return days, costs


async def _forget() -> None:
    async with session_maker() as db:
        for model in (EndpointDayStat, RoutedCostDay, EndpointRefusalHour, EndpointStatCursor):
            await db.execute(delete(model))
        await db.commit()


def _mixed(now: datetime) -> list[dict]:
    """Calls that meet every rule, over the days and hours of the window."""
    pick = random.Random(7)
    rows = [dict(created_at=now - timedelta(minutes=pick.randrange(5, 6 * 24 * 60)),
                 org_id=pick.choice((1, 2, 3)), endpoint_id=pick.choice((EP, FINDER, ASYNC, None)),
                 status_code=pick.choice((200, 200, 200, 404, 405, 422, 502)), duration_ms=pick.choice((None, 80, 900)),
                 hit=pick.choice((None, True, False)), cost_observed_micro=pick.choice((None, 0, 5000)),
                 refused_by=pick.choice((None, None, None, "balance")),
                 outcome=pick.choice((None, None, "hit", "miss", "not_found", "error", "failed")),
                 verdict=pick.choice((None, "valid", "catch_all"))) for _ in range(300)]
    rows += [dict(created_at=now - timedelta(minutes=pick.randrange(5, 3000)), org_id=pick.choice((1, 2)),
                  endpoint_id=ROUTED, route_cost_hit=pick.choice((True, False)),
                  cost_charged_micro=pick.choice((None, 700))) for _ in range(40)]
    rows += [dict(created_at=now - timedelta(minutes=12), status_code=status, call_ref=ref,
                  routed_fallback=flag) for status, ref, flag in (
                      (200, "legacy:r1", None), (502, "direct", True), (200, "first:r2", False))]
    rows += [dict(created_at=now - timedelta(minutes=10 + n % 3), org_id=1 + n % 3, status_code=429, duration_ms=20,
                  credential_tier=("platform", "byok")[n % 7 == 0], kind=("call", "async_poll")[n % 11 == 0])
             for n in range(90)]
    return [*rows, dict(created_at=now - timedelta(minutes=3)), dict(created_at=now - timedelta(minutes=1))]


@needs_clickhouse
async def test_both_sources_store_the_same_numbers(ch, monkeypatch):
    now = utcnow_naive()
    await _store(*_mixed(now))
    await _copy(ch)
    assert (await catalog_stats.refresh(session_maker, now=now))["caught_up"]
    folded = await _stored()
    assert len(folded[0]) > 10 and folded[1] and any(day[-2] for day in folded[0].values())

    await _forget()
    _source(monkeypatch, "clickhouse")
    result = await catalog_stats_clickhouse.run(session_maker, now=now)
    assert result["caught_up"]
    # The newest minute before the newest call waits here; the fold waits for the newest minute of the clock.
    assert await _stored() == folded


@needs_clickhouse
async def test_the_fold_goes_on_where_clickhouse_stopped(ch, monkeypatch):
    """Going back to `postgres` counts no call twice and none never."""
    now = utcnow_naive()
    await _store(*_mixed(now))
    await _copy(ch)
    _source(monkeypatch, "clickhouse")
    await catalog_stats_clickhouse.run(session_maker, now=now)
    await _store(*(dict(created_at=now + timedelta(minutes=1), status_code=s) for s in (200, 200, 502)))
    _source(monkeypatch, "postgres")
    later = now + timedelta(minutes=5)
    await catalog_stats_clickhouse.run(session_maker, now=later)
    resumed, costs = await _stored()
    await _forget()
    await catalog_stats.refresh(session_maker, now=later)
    whole, whole_costs = await _stored()
    # Refusals of the day of the change are kept, not added up again (`limited` never goes down).
    assert {k: v[:-2] for k, v in resumed.items()} == {k: v[:-2] for k, v in whole.items()} and costs == whole_costs


@needs_clickhouse
async def test_a_late_result_and_a_removed_call_replace_what_was_stored(ch, monkeypatch):
    now = utcnow_naive()
    await _store(*(dict(created_at=now - timedelta(minutes=9, seconds=n), endpoint_id=ASYNC) for n in range(6)),
                 dict(created_at=now - timedelta(minutes=8), endpoint_id=FINDER),
                 *(dict(created_at=now - timedelta(minutes=5 - n)) for n in range(3)))
    await _copy(ch)
    _source(monkeypatch, "clickhouse")
    await catalog_stats_clickhouse.run(session_maker, now=now)
    async with session_maker() as db:
        await db.execute(delete(CallRecord).where(CallRecord.endpoint_id == FINDER))
        for call in (await db.execute(select(CallRecord).where(CallRecord.endpoint_id == ASYNC))).scalars():
            call.hit = True
        await mark_dirty(db, {(ASYNC, f"{now:%Y-%m-%d}")}, now=now - timedelta(hours=3))
        await db.commit()
    _admin("TRUNCATE TABLE callrecord", ch)
    await _copy(ch)
    await catalog_stats_clickhouse.run(session_maker, now=now)
    days, _ = await _stored()
    assert FINDER not in {endpoint_id for endpoint_id, _ in days}
    assert sum(day[4] for (endpoint_id, _), day in days.items() if endpoint_id == ASYNC) == 6
    # The mark is older than readers bear; left there, the tool would show as unmeasured.
    assert (await PostgresEndpointObservationReader(session_maker).get_many([ASYNC]))[ASYNC]["samples"] == 6
    async with session_maker() as db:
        assert (await db.execute(select(EndpointStatDirty))).first() is None


@needs_clickhouse
async def test_compare_counts_here_and_names_the_differences(ch, monkeypatch):
    now = utcnow_naive().replace(hour=12)
    yesterday = now - timedelta(days=1)
    await _store(*(dict(created_at=yesterday + timedelta(seconds=n)) for n in range(10)),
                 *(dict(created_at=now - timedelta(minutes=5 - n)) for n in range(4)))
    await catalog_stats.refresh(session_maker, now=now - timedelta(hours=3))
    before = await _stored()
    await _copy(ch)
    _admin(f"ALTER TABLE callrecord DELETE WHERE created_at < '{yesterday + timedelta(seconds=2)}' "
           "SETTINGS mutations_sync = 1", ch)
    _source(monkeypatch, "compare")
    result = await catalog_stats_clickhouse.run(session_maker, now=now)
    day = result["compare"][f"{yesterday:%Y-%m-%d}"]
    assert day["calls"] == [10, 8] and day["n"] == day["ok"] == {"endpoints": 1, "calls": 2}
    assert f"{now:%Y-%m-%d}" not in result["compare"] and result["caught_up"]
    key = (EP, f"{yesterday:%Y-%m-%d}")
    assert (await _stored())[0][key] == before[0][key]


def _answers(monkeypatch, now: datetime, calls: dict[str, int], fail: str = "", newest: tuple = ()) -> None:
    """A ClickHouse with that many good calls in the first slice of each day. The ids of a day end with
    its number times 100."""
    async def query(sql, params, **_):
        day = f"{params['since']:%Y-%m-%d}"
        if "count(), max(id)" in sql:
            if params["since"].hour == 0 and params["until"] - params["since"] == timedelta(days=1):
                return [[calls.get(day, 0), params["since"].day * 100, f"{day} 23:59:59"]]
            made = [t for t in newest or (now - timedelta(minutes=9), now - timedelta(minutes=2))
                    if params["since"] <= t < params["until"]]
            return [[len(made), now.day * 100 - 50, str(max(made, default=now))]]
        if day == fail:
            raise clickhouse.ClickHouseUnavailable("down")
        if "groupArraySample" not in sql or params["since"].hour or not calls.get(day):
            return []
        return [[EP, 200, None, None, None, None, 0, calls[day], str(params["since"]), calls[day], [10] * calls[day]]]
    monkeypatch.setattr(clickhouse, "query", query)
    monkeypatch.setattr(clickhouse, "JOB_RETRY_S", 0)


NOON = datetime(2026, 10, 20, 12, 30)


async def _set_up(stored: dict[str, int], reached: datetime = NOON, cursor_id: int = 1) -> None:
    async with session_maker() as db:
        db.add(EndpointStatCursor(id=catalog_stats.CURSOR_ID, cursor_id=cursor_id, watermark=reached,
                                  caught_up_at=reached, updated_at=NOON - timedelta(hours=1)))
        for day, n in stored.items():
            db.add(EndpointDayStat(endpoint_id=EP, day=day, n=n, ok=n))
        await db.commit()


async def _counted(day: str) -> int | None:
    async with session_maker() as db:
        row = await db.get(EndpointDayStat, (EP, day))
        return row and row.n


async def _cursor() -> EndpointStatCursor:
    async with session_maker() as db:
        return await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID)


async def test_a_day_that_is_gone_from_the_copy_is_kept(clients, monkeypatch):
    await _set_up({"2026-10-19": 100})
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-20": 40})
    result = await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert result["refused"] == ["2026-10-19"] and result["caught_up"]
    assert await _counted("2026-10-19") == 100 and await _counted("2026-10-20") == 40


async def test_the_position_does_not_pass_a_day_that_is_gone_from_the_copy(clients, monkeypatch):
    reached = datetime(2026, 10, 19, 9)
    await _set_up({"2026-10-19": 5}, reached=reached)
    async with session_maker() as db:
        db.add(CallRecord(id=7, user_email="a@b.c", tool_name=EP, method="GET", path="/x", status_code=200,
                          endpoint_id=EP, created_at=reached + timedelta(hours=1)))
        await db.commit()
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-20": 40})
    with pytest.raises(clickhouse.ClickHouseUnavailable, match="no call of 2026-10-19"):
        await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert await _counted("2026-10-19") == 5 and (await _cursor()).watermark == reached
    async with session_maker() as db:   # the only team of that day is deleted: the day does not stop the others
        await db.delete(await db.get(CallRecord, 7))
        for call_id, refused_by in ((8, "balance"), (1951, None)):   # not counted, and not counted yet
            db.add(CallRecord(id=call_id, user_email="a@b.c", tool_name=EP, method="GET", path="/x", status_code=402,
                              endpoint_id=EP, refused_by=refused_by, created_at=reached + timedelta(hours=1)))
        await mark_dirty(db, {(EP, "2026-10-19")}, now=NOON - timedelta(minutes=5))
        await db.commit()
    assert (await catalog_stats_clickhouse.run(session_maker, now=NOON))["refused"] == ["2026-10-19"]
    assert await _counted("2026-10-19") == 5 and (await _cursor()).cursor_id == 1950
    async with session_maker() as db:
        assert not (await db.execute(select(EndpointStatDirty.day))).scalars().all()


async def test_a_day_that_can_wait_does_not_hold_up_today(clients, monkeypatch):
    await _set_up({})
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-20": 40}, fail="2026-10-19")
    with pytest.raises(clickhouse.ClickHouseUnavailable):
        await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert await _counted("2026-10-20") == 40 and (await _cursor()).updated_at == NOON


@pytest.mark.parametrize("fail, cursor_id, watermark", [
    ("2026-10-18", 1, "2026-10-18 09:00:00"),
    ("2026-10-19", 1800, "2026-10-18 23:59:59"),
    ("2026-10-20", 1900, "2026-10-19 23:59:59"),
])
async def test_the_position_never_passes_a_day_that_is_not_counted(clients, monkeypatch, fail, cursor_id, watermark):
    """Else the fold, going on from it, would never count the rest of that day."""
    await _set_up({"2026-10-18": 5}, reached=datetime(2026, 10, 18, 9))
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-18": 10, "2026-10-19": 20, "2026-10-20": 30}, fail=fail)
    with pytest.raises(clickhouse.ClickHouseUnavailable):
        await catalog_stats_clickhouse.run(session_maker, now=NOON)
    state = await _cursor()
    assert (state.cursor_id, str(state.watermark)) == (cursor_id, watermark)
    _answers(monkeypatch, NOON, {"2026-10-18": 10, "2026-10-19": 20, "2026-10-20": 30})
    await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert [await _counted(f"2026-10-{day}") for day in (18, 19, 20)] == [10, 20, 30]
    assert (await _cursor()).cursor_id == 1950


async def test_a_first_run_that_stops_has_a_position(clients, monkeypatch):
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-01": 10, "2026-10-02": 20}, fail="2026-10-03")
    with pytest.raises(clickhouse.ClickHouseUnavailable):
        await catalog_stats_clickhouse.run(session_maker, now=NOON)
    state = await _cursor()
    assert state.cursor_id == 200 and state.caught_up_at is None


async def test_a_copy_behind_the_stored_counts_replaces_nothing(clients, monkeypatch):
    await _set_up({"2026-10-20": 30}, cursor_id=1951)
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-20": 29})
    assert (await catalog_stats_clickhouse.run(session_maker, now=NOON))["behind"]
    assert await _counted("2026-10-20") == 30


async def test_a_quiet_registry_counts_and_a_copy_that_stands_still_ages(clients, monkeypatch):
    await _set_up({})
    _source(monkeypatch, "clickhouse")
    last = NOON - timedelta(minutes=100)
    _answers(monkeypatch, NOON, {"2026-10-20": 1}, newest=(last,))
    assert (await catalog_stats_clickhouse.run(session_maker, now=NOON))["caught_up"]
    assert (await _cursor()).caught_up_at == last
    before = NOON - timedelta(minutes=10)   # a lone call after a pause: the copy is fresh, the call may have neighbours
    _answers(monkeypatch, NOON, {"2026-10-20": 1}, newest=(last, before))
    await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert ((await _cursor()).caught_up_at, (await _cursor()).watermark) == (before, last)
    settled = NOON - timedelta(minutes=16)
    _answers(monkeypatch, NOON, {"2026-10-20": 1}, newest=(last, settled))
    await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert (await _cursor()).watermark == settled
    _answers(monkeypatch, NOON, {"2026-10-20": 1}, newest=(NOON - timedelta(hours=3),))
    with pytest.raises(clickhouse.ClickHouseUnavailable, match="stands still"):
        await catalog_stats_clickhouse.run(session_maker, now=NOON)


async def test_a_mark_stays_until_its_day_is_counted(clients, monkeypatch):
    await _set_up({"2026-10-15": 5, "2026-10-19": 5})
    async with session_maker() as db:
        (await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID)).updated_at = NOON - timedelta(minutes=5)
        await mark_dirty(db, {(EP, "2026-10-15")}, now=NOON - timedelta(hours=2))
        await mark_dirty(db, {(EP, "2026-10-19")}, now=NOON - timedelta(minutes=20))
        await db.commit()
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-15": 6, "2026-10-19": 6, "2026-10-20": 6})
    await catalog_stats_clickhouse.run(session_maker, now=NOON)
    async with session_maker() as db:
        assert (await db.execute(select(EndpointStatDirty.day))).scalars().all() == ["2026-10-19"]
    assert await _counted("2026-10-15") == 6 and await _counted("2026-10-19") == 5


async def test_grouped_fallback_counts_survive_replacing_and_comparing_a_day(clients, monkeypatch):
    day = datetime(2026, 10, 20)

    async def query(sql, params, **_):
        if "groupArraySample" not in sql:
            return []
        return [[EP, status, None, None, None, None, fallback, calls, str(day), 0, []]
                for status, fallback, calls in ((200, 0, 6), (200, 1, 2), (502, 1, 3))]

    monkeypatch.setattr(clickhouse, "query", query)
    grouped = await catalog_stats_clickhouse.read_day(day, 11, day + timedelta(hours=1))
    tally = grouped.tallies[EP]
    assert (tally.n, tally.ok, tally.bad, tally.fallback_ok, tally.fallback_bad) == (11, 8, 3, 2, 3)
    async with session_maker() as db:
        assert await catalog_stats.replace_day(db, "2026-10-20", grouped, NOON) == 1
        await db.commit()
        stored = await catalog_stats.stored_day(db, "2026-10-20")
        assert stored.tallies[EP].first_choice_counts() == (6, 0)
        tally.fallback_bad = 0
        diff = catalog_stats_clickhouse.difference(stored, grouped)
        assert diff["fallback_bad"] == {"endpoints": 1, "calls": 3}
        assert diff["largest_ok_rate_move"]["by"] == 0.3333
        assert await catalog_stats.replace_day(db, "2026-10-20", grouped, NOON) == 1


async def test_a_day_with_the_same_counts_becomes_trusted(clients, monkeypatch):
    await _set_up({"2026-10-20": 6})
    _source(monkeypatch, "clickhouse")
    _answers(monkeypatch, NOON, {"2026-10-20": 6})
    async with session_maker() as db:
        row = await db.get(EndpointDayStat, (EP, "2026-10-20"))
        row.last_ok_at, row.latency_seen, row.verdicts = datetime(2026, 10, 20), 6, {}
        await db.commit()
    await catalog_stats_clickhouse.run(session_maker, now=NOON)
    async with session_maker() as db:
        assert (await db.get(EndpointDayStat, (EP, "2026-10-20"))).terminal_reconciled


async def test_a_clickhouse_that_is_down_does_not_fail_a_compare(clients, monkeypatch):
    await _set_up({})
    _source(monkeypatch, "compare")
    _answers(monkeypatch, NOON, {}, fail="2026-10-19")
    result = await catalog_stats_clickhouse.run(session_maker, now=NOON)
    assert result["compare"] == {"failed": "down"} and result["caught_up"]


@pytest.mark.parametrize("last_run, at, days_back", [
    ("2026-10-20 12:25", "2026-10-20 12:30", [0]),
    ("2026-10-20 12:55", "2026-10-20 13:00", [0, 1]),
    ("2026-10-20 00:20", "2026-10-20 00:25", [0, 1]),
    ("2026-10-19 23:58", "2026-10-20 00:03", [1, 0]),
    ("2026-10-20 09:55", "2026-10-20 10:00", [0, 7, 6, 5, 4, 3, 2, 1]),
    ("2026-10-17 12:00", "2026-10-20 09:00", [3, 2, 1, 0]),
    ("2026-10-19 09:00", "2026-10-20 11:00", [1, 0, 7, 6, 5, 4, 3, 2]),
    ("2026-01-01 00:00", "2026-10-20 09:00", list(range(30, -1, -1))),
    (None, "2026-10-20 09:00", list(range(30, -1, -1))),
])
def test_days_that_are_due(last_run, at, days_back):
    at = datetime.fromisoformat(at)
    before = last_run and EndpointStatCursor(id="x", watermark=datetime.fromisoformat(last_run),
                                             updated_at=datetime.fromisoformat(last_run))
    assert [(at.date() - day.date()).days for day in catalog_stats_clickhouse.due(before, at)] == days_back


def test_a_joint_sample_weighs_each_part_by_its_calls():
    rng = random.Random(1)
    big, small = list(range(1000, 1400)), [1, 2, 3]
    drawn = Counter(value > 999 for _ in range(200) for value in stats.joint_sample([(3600, big), (400, list(range(400)))], rng))
    assert 0.88 < drawn[True] / drawn.total() < 0.92 and drawn.total() == 200 * stats.LATENCY_SAMPLE
    assert sorted(stats.joint_sample([(3, small), (2, [8, 9])], rng)) == [1, 2, 3, 8, 9]
    first = Counter(value > 999 for _ in range(200) for value in stats.joint_sample([(3600, big), (400, list(range(400)))], rng)[:50])
    assert 0.86 < first[True] / first.total() < 0.94   # a reader may take only the first few
    assert stats.joint_sample([]) == []


def test_clickhouse_as_the_source_needs_its_address():
    with pytest.raises(ValidationError, match="catalog_stats_source needs old_calls_url"):
        Settings(catalog_stats_source="compare", old_calls_url="")
