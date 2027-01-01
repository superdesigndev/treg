"""`treg-worker usage rollup` with the calls read from ClickHouse (`usage_rollup_source`).

The tests that need a real one skip without TREG_TEST_CLICKHOUSE_URL, like those of old calls."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import random
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from conftest import seed_teams
from test_old_calls import ADMIN, TABLE, _admin, needs_clickhouse
from treg.application import call_usage_rollup as rollup, call_usage_rollup_clickhouse as source
from treg.config import Settings, get_settings
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import clickhouse, team_guard
from treg.infra.db import session_maker
from treg.models import CallRecord, CallUsageCursor, CallUsageDay, Org
from treg.timeutil import utcnow_naive

COLUMNS = ("id", "org_id", "user_email", "tool_name", "kind", "client", "created_at")
_databases = itertools.count()


@pytest.fixture(scope="module")
def login():
    name, url = f"usagerollup_{os.getpid()}_{next(_databases)}", urlsplit(ADMIN)
    _admin(f"CREATE DATABASE {name}")
    _admin(TABLE, name)
    _admin(f"CREATE USER {name} IDENTIFIED BY 'reader' DEFAULT DATABASE {name} SETTINGS readonly = 2")
    _admin(f"GRANT SELECT ON {name}.callrecord TO {name}")
    yield name, f"{url.scheme}://{url.hostname}:{url.port}"
    _admin(f"DROP USER {name}")
    _admin(f"DROP DATABASE {name}")


@pytest.fixture
async def ch(clients, login, monkeypatch):
    """A caught-up rollup over an empty table, and the setting on."""
    name, url = login
    _admin("TRUNCATE TABLE callrecord", name)
    for key, value in {"old_calls_url": url, "old_calls_user": name, "old_calls_password": "reader",
                       "old_calls_after_days": 2, "usage_rollup_source": "clickhouse"}.items():
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(clickhouse, "JOB_RETRY_S", 0)
    await seed_teams(1, 2, 3)
    async with session_maker() as db:
        for model in (CallRecord, CallUsageDay, CallUsageCursor):
            await db.execute(delete(model))
        await db.commit()
    await rollup.refresh()
    return name


async def _store(*rows: dict) -> list[int]:
    async with session_maker() as db:
        calls = [CallRecord(**{"org_id": 1, "user_email": "a@b.c", "tool_name": "x", "method": "GET", "path": "/x",
                               "status_code": 200, "client": "cli", **row}) for row in rows]
        for one in calls:
            db.add(one)
            await db.flush()
        ids = [one.id for one in calls]
        await db.commit()
    return ids


async def _copy(database: str, *, upto: int | None = None) -> None:
    """Every call in two copies, an outdated one stored last."""
    async with session_maker() as db:
        rows = [{c: getattr(one, c) for c in COLUMNS} for one in (await db.execute(select(CallRecord))).scalars()
                if upto is None or one.id <= upto]
    for loaded, change in (("2026-01-02 00:00:00", {}), ("2026-01-01 00:00:00", {"client": "outdated"})):
        _admin(f"INSERT INTO callrecord ({', '.join(COLUMNS)}, _loaded_at) FORMAT JSONEachRow", database, "\n".join(
            json.dumps({**row, "org_id": row["org_id"] or 0, **change, "created_at": str(row["created_at"]),
                        "_loaded_at": loaded}) for row in rows))


async def _days() -> dict:
    async with session_maker() as db:
        return {(d.org_id, d.day, d.user_email, d.kind, d.tool_name, d.client): (d.calls, d.last_at)
                for d in (await db.execute(select(CallUsageDay))).scalars()}


async def _cursor() -> int:
    async with session_maker() as db:
        return (await db.get(CallUsageCursor, rollup.CURSOR_ID)).cursor_id


async def _rewind(cursor_id: int) -> None:
    async with session_maker() as db:
        await db.execute(delete(CallUsageDay))
        (await db.get(CallUsageCursor, rollup.CURSOR_ID)).cursor_id = cursor_id
        await db.commit()


def _mixed(now: datetime) -> list[dict]:
    pick = random.Random(7)
    ages = sorted((pick.randrange(20, 40 * 24 * 60) for _ in range(300)), reverse=True)   # some before the history
    return [dict(created_at=now - timedelta(minutes=age), org_id=pick.choice((1, 2, 3, None)),
                 user_email=pick.choice(("a@b.c", "é@b.c", "")), kind=pick.choice(("call", "local_run")),
                 tool_name=pick.choice(("x", "y\t'z'")), client=pick.choice(("cli", ""))) for age in ages]


@needs_clickhouse
async def test_both_sources_add_the_same_numbers(ch, monkeypatch):
    now, before = utcnow_naive(), await _cursor()
    await _store(*_mixed(now), dict(created_at=now))      # the newest waits, in both
    await _copy(ch)
    monkeypatch.setattr(source, "STEP", 70)
    out = await source.run(max_rows=10_000)
    mine, end = await _days(), await _cursor()
    assert out["source"] == "clickhouse" and out["caught_up"] and out["buckets"] == len(mine)
    assert out["rows"] == sum(n for n, _ in mine.values()) > 0
    await _rewind(before)
    await rollup.refresh()
    assert (mine, end) == (await _days(), await _cursor())


@needs_clickhouse
async def test_the_sources_go_on_from_each_other_and_count_nothing_twice(ch, monkeypatch):
    now = utcnow_naive()
    old = [dict(created_at=now - timedelta(minutes=60 - n)) for n in range(30)]
    await _store(*old[:10])
    await _copy(ch)
    await source.run(max_rows=10_000)
    await _store(*old[10:20])
    monkeypatch.setattr(get_settings(), "usage_rollup_source", "postgres")
    assert "source" not in await source.run(max_rows=10_000)
    monkeypatch.setattr(get_settings(), "usage_rollup_source", "clickhouse")
    await _store(*old[20:], dict(created_at=now))
    await _copy(ch)
    for _ in range(2):
        await source.run(max_rows=10_000)
    assert sum(n for n, _ in (await _days()).values()) == 30


@needs_clickhouse
async def test_a_run_stops_at_max_rows_and_the_next_goes_on(ch):
    now = utcnow_naive()
    await _store(*(dict(created_at=now - timedelta(minutes=50 - n)) for n in range(10)), dict(created_at=now))
    await _copy(ch)
    first = await source.run(max_rows=4)
    second = await source.run(max_rows=100)
    assert (first["rows"], first["caught_up"], second["rows"], second["caught_up"]) == (4, False, 6, True)


@needs_clickhouse
async def test_calls_beside_the_newest_copied_one_wait(ch):
    now = utcnow_naive()
    ids = await _store(*(dict(created_at=now - timedelta(seconds=s)) for s in (300, 200, 100, 70, 30)))
    await _copy(ch, upto=ids[3])        # the copy's newest is 70 s old: what is younger than 130 s waits
    await source.run(max_rows=100)
    assert await _cursor() == ids[1]
    await _copy(ch)                     # the newest is 30 s old: what is younger than 90 s waits
    await source.run(max_rows=100)
    assert await _cursor() == ids[2]


@needs_clickhouse
@pytest.mark.parametrize("age", [timedelta(minutes=1), timedelta(hours=3)])
async def test_ids_that_the_copy_passed_over_are_counted_once_they_arrive(ch, age):
    """A batch gets its ids first and commits after a later one: the copy sees the later one alone."""
    now, before = utcnow_naive(), await _cursor()
    ids = await _store(*(dict(created_at=now - age) for _ in range(21)))
    async with session_maker() as db:
        late = (await db.execute(select(CallRecord).where(CallRecord.id < ids[-1]))).scalars().all()
        late = [{c: getattr(one, c) for c in COLUMNS} for one in late]
        await db.execute(delete(CallRecord).where(CallRecord.id < ids[-1]))
        await db.commit()
    await _copy(ch)
    await source.run(max_rows=100)
    assert await _cursor() == before
    await _store(*late, dict(created_at=now + timedelta(minutes=5)))
    await _copy(ch)
    await source.run(max_rows=100)
    assert sum(n for n, _ in (await _days()).values()) == 21


@needs_clickhouse
async def test_a_team_being_deleted_keeps_its_batch_for_the_next_run(ch, monkeypatch):
    now = utcnow_naive()
    await _store(*(dict(created_at=now - timedelta(minutes=age)) for age in (30, 5)))
    await _copy(ch)
    before = await _cursor()

    async def busy(db, orgs, *, guard):
        return set()
    with monkeypatch.context() as m:
        m.setattr(team_guard, "try_share", busy)
        out = await source.run(max_rows=100)
    assert not out["caught_up"] and await _cursor() == before and not await _days()
    assert (await source.run(max_rows=100))["rows"] == 1


@needs_clickhouse
async def test_calls_of_a_deleted_team_are_left_out(ch):
    now = utcnow_naive()
    await _store(*(dict(created_at=now - timedelta(minutes=30), org_id=org) for org in (1, 2, 2)), dict(created_at=now))
    await _copy(ch)
    async with session_maker() as db:
        await cascade_delete_org(await db.get(Org, 2), db)
        await db.commit()
    out = await source.run(max_rows=100)
    assert out["rows"] == 1 and {bucket[0] for bucket in await _days()} == {1}


@needs_clickhouse
async def test_overlapping_runs_add_the_same_calls_once(ch, monkeypatch):
    now = utcnow_naive()
    await _store(*(dict(created_at=now - timedelta(minutes=50)) for _ in range(40)), dict(created_at=now))
    await _copy(ch)
    monkeypatch.setattr(source, "STEP", 10)
    await asyncio.gather(source.run(max_rows=100), source.run(max_rows=100))
    await source.run(max_rows=100)
    assert sum(n for n, _ in (await _days()).values()) == 40


@needs_clickhouse
async def test_a_copy_that_stands_still_fails_the_run_and_a_quiet_registry_does_not(ch):
    now = utcnow_naive()
    before = await _cursor()
    assert (await source.run(max_rows=100))["caught_up"]
    await _store(dict(created_at=now - timedelta(minutes=30)))
    assert (await source.run(max_rows=100))["rows"] == 0          # not copied yet, and not for long
    with pytest.raises(clickhouse.ClickHouseUnavailable, match="behind"):
        await source.run(max_rows=100, now=now + timedelta(hours=1))
    assert await _cursor() == before and not await _days()


async def test_no_answer_changes_nothing(clients, monkeypatch):
    await rollup.refresh()
    before = (await _cursor(), await _days())
    for key, value in {"old_calls_url": "http://127.0.0.1:9", "old_calls_user": "u", "old_calls_password": "p",
                       "usage_rollup_source": "clickhouse"}.items():
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(clickhouse, "JOB_RETRY_S", 0)
    with pytest.raises(clickhouse.ClickHouseUnavailable):
        await source.run(max_rows=100)
    assert (await _cursor(), await _days()) == before


async def test_the_first_build_reads_this_database(clients, monkeypatch):
    async with session_maker() as db:
        await db.execute(delete(CallUsageCursor))
        await db.commit()
    monkeypatch.setattr(get_settings(), "usage_rollup_source", "clickhouse")   # no address: it must not be asked
    out = await source.run(max_rows=10_000)
    assert out["caught_up"] and "source" not in out


def test_the_source_needs_an_address():
    with pytest.raises(ValidationError, match="usage_rollup_source needs old_calls_url"):
        Settings(usage_rollup_source="clickhouse", old_calls_url="", _env_file=None)
