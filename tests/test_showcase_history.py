"""The history of a new /showcase activity source, read from old calls (docs/context/architecture/showcase.md).

The tests that need a real ClickHouse skip without TREG_TEST_CLICKHOUSE_URL, like those of old calls."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, select, update

import test_old_calls
from test_old_calls import FAILURES, _configure, clickhouse_login, copy, needs_clickhouse, server  # noqa: F401
from test_showcase_leaderboard import NEWEST, NOW, TODAY, _approved, _calls, _tim
from treg.application import old_calls, showcase
from treg.domain import showcase as rules
from treg.domain.governance.teams import cascade_delete_org
from treg.infra.db import _engine as engine, session_maker
from treg.models import CallRecord, Org, ShowcaseCursor, ShowcaseWeek

LINE = datetime(TODAY.year, TODAY.month, TODAY.day) - timedelta(days=test_old_calls.DAYS)
SINCE = rules.window_start(TODAY)


@pytest.fixture
async def team(clients) -> int:
    """A team older than the window with a listed app; no call yet."""
    _, org_id = await _tim()
    await _approved(org_id)
    async with session_maker() as db:
        await db.execute(delete(CallRecord))
        await db.execute(update(Org).values(created_at=datetime(2020, 1, 1)))
        await db.commit()
    return org_id


@pytest.fixture
def ch(clickhouse_login, monkeypatch):
    name, url = clickhouse_login
    test_old_calls._admin("TRUNCATE TABLE callrecord", name)
    _configure(monkeypatch, url, name)
    monkeypatch.setattr(old_calls, "day_start_utc", lambda: datetime(TODAY.year, TODAY.month, TODAY.day))
    return name


def _off(monkeypatch) -> None:
    monkeypatch.setattr(showcase.old_calls, "line", lambda: None)


async def _drop_old() -> None:
    async with session_maker() as db:
        await db.execute(delete(CallRecord).where(CallRecord.created_at < LINE))
        await db.commit()


async def _weeks() -> dict:
    async with session_maker() as db:
        return {(w.org_id, w.api_key_id, w.week_start): (w.calls, w.active_days, w.providers, w.categories)
                for w in (await db.execute(select(ShowcaseWeek))).scalars()}


async def _forget() -> None:
    async with session_maker() as db:
        for model in (ShowcaseWeek, ShowcaseCursor):
            await db.execute(delete(model))
        await db.commit()


async def _history(org_id: int) -> None:
    start = datetime(SINCE.year, SINCE.month, SINCE.day)
    await _calls(org_id, start - timedelta(seconds=1), 5)          # before the window
    await _calls(org_id, start, 2)
    await _calls(org_id, start + timedelta(days=3), 3, provider="anyapi", endpoint="anyapi.x.search.posts")
    await _calls(org_id, start + timedelta(days=4), 4, refused_by="policy")
    await _calls(org_id, start + timedelta(days=5), 2, provider=None, endpoint="unlisted.tool")
    await _calls(org_id, LINE - timedelta(seconds=1), 3)


@needs_clickhouse
@pytest.mark.parametrize("recent", [0, 2])
async def test_a_new_source_gets_the_same_weeks_as_from_a_whole_callrecord(team, ch, monkeypatch, recent):
    await _history(team)
    await _calls(team, LINE, recent)
    await _calls(None, LINE, 1)     # of no team; SQLite gives a dropped highest id again
    with monkeypatch.context() as m:
        _off(m)
        await showcase.refresh_activity(now=NOW)
    expected = await _weeks()
    assert sum(week[0] for week in expected.values()) == 10 + recent
    await _forget()
    await copy(ch)
    await _drop_old()
    first = await showcase.refresh_activity(now=NOW)
    assert first["caught_up"] and first["calls"] == recent and await _weeks() == expected
    await _calls(team, NOW - timedelta(hours=1), 1)
    assert (await showcase.refresh_activity(now=NOW))["calls"] == 1    # goes on from there, once
    assert sum(week[0] for week in (await _weeks()).values()) == 11 + recent


@needs_clickhouse
async def test_calls_that_both_sides_hold_count_once(team, ch):
    await _history(team)
    await _calls(team, LINE + timedelta(hours=1), 2)
    await copy(ch)
    await showcase.refresh_activity(now=NOW)
    assert sum(week[0] for week in (await _weeks()).values()) == 12


@needs_clickhouse
async def test_a_key_gets_only_its_own_history_and_a_known_source_none(team, ch):
    await _calls(team, LINE - timedelta(days=1), 3, key=7)
    await _calls(team, LINE - timedelta(days=1), 2, key=8)
    await copy(ch)
    await _drop_old()
    await showcase._add_history(session_maker, (team, 7), since=SINCE, line=LINE, domains={})
    await showcase._add_history(session_maker, (team, 7), since=SINCE, line=LINE, domains={})   # a second run at once
    assert [(key[1], week[0]) for key, week in (await _weeks()).items()] == [(7, 3)]


@needs_clickhouse
async def test_calls_from_before_the_team_was_made_are_not_its_history(team, ch):
    await _calls(team, LINE - timedelta(days=3), 3)
    await _calls(team, LINE - timedelta(days=1), 1)
    await copy(ch)
    await _drop_old()
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == team).values(created_at=LINE - timedelta(days=2)))
        await db.commit()
    await showcase.refresh_activity(now=NOW)
    assert sum(week[0] for week in (await _weeks()).values()) == 1


@needs_clickhouse
async def test_the_split_takes_the_lowest_recent_id_when_ids_and_times_disagree(team, ch):
    await _calls(team, LINE - timedelta(days=1), 3)
    await _calls(team, LINE + timedelta(milliseconds=2), 1, provider="late")
    await _calls(team, LINE + timedelta(milliseconds=1), 1)
    await copy(ch)
    await _drop_old()
    await showcase.refresh_activity(now=NOW, max_rows=0)      # the first run ends before callrecord's part
    await showcase.refresh_activity(now=NOW)
    assert sum(week[0] for week in (await _weeks()).values()) == 5


@needs_clickhouse
async def test_calls_still_being_committed_at_the_start_are_counted_later(team, ch):
    await _calls(team, LINE - timedelta(days=1), 3)
    await copy(ch)
    await _calls(team, NOW - timedelta(minutes=1), 21)
    async with session_maker() as db:      # all but the last are not committed yet
        ids = (await db.execute(select(CallRecord.id).order_by(CallRecord.id.desc()).limit(21))).scalars().all()
        await db.execute(update(CallRecord).where(CallRecord.id.in_(ids[1:])).values(org_id=None))
        await db.commit()
    await showcase.refresh_activity(now=NOW)
    async with session_maker() as db:
        await db.execute(update(CallRecord).where(CallRecord.id.in_(ids[1:])).values(org_id=team))
        await db.commit()
    await showcase.refresh_activity(now=NOW + timedelta(minutes=10))
    assert sum(week[0] for week in (await _weeks()).values()) == 24


@needs_clickhouse
async def test_a_line_before_the_window_reads_nothing_from_before_the_window(team, ch, monkeypatch):
    monkeypatch.setattr(old_calls.get_settings(), "old_calls_after_days", 60)
    await _calls(team, datetime(SINCE.year, SINCE.month, SINCE.day) - timedelta(days=5), 9)
    await _calls(team, NOW - timedelta(hours=1), 2)
    assert (await showcase.refresh_activity(now=NOW))["calls"] == 2


@needs_clickhouse
async def test_a_cursor_that_another_run_removed_starts_with_its_history_in_the_next_run(team, ch, monkeypatch):
    await _calls(team, LINE - timedelta(days=1), 3)
    await _calls(team, LINE + timedelta(days=1), 1)
    await copy(ch)
    await _drop_old()
    await showcase.refresh_activity(now=NOW)
    fold = showcase._fold_batch

    async def removed_first(db, source, **kw):
        await _forget()
        return await fold(db, source, **kw)
    with monkeypatch.context() as m:
        m.setattr(showcase, "_fold_batch", removed_first)
        await showcase.refresh_activity(now=NOW)
    assert not await _weeks()
    await showcase.refresh_activity(now=NOW)
    assert sum(week[0] for week in (await _weeks()).values()) == 4


@needs_clickhouse
async def test_a_team_deleted_while_its_history_is_read_does_not_stop_the_run(team, ch, monkeypatch):
    await _calls(team, LINE - timedelta(days=1), 3)
    await copy(ch)
    read = old_calls.upstream_by_day

    async def deleted_meanwhile(*args, **kw):
        found = await read(*args, **kw)
        async with session_maker() as db:
            await cascade_delete_org(await db.get(Org, team), db)
            await db.commit()
        return found
    monkeypatch.setattr(old_calls, "upstream_by_day", deleted_meanwhile)
    await showcase.refresh_activity(now=NOW)
    if engine.dialect.name == "postgresql":   # SQLite does not check the key
        assert not await _weeks()


async def test_a_new_source_waits_while_old_calls_cannot_be_read(team, monkeypatch):
    await _calls(team, datetime(NEWEST.year, NEWEST.month, NEWEST.day, 9), 2)
    async with server(monkeypatch, FAILURES["error"]):
        monkeypatch.setattr(old_calls, "day_start_utc", lambda: datetime(TODAY.year, TODAY.month, TODAY.day))
        out = await showcase.refresh_activity(now=NOW)
    assert (out["without_history"], out["caught_up"], out["calls"]) == (1, False, 0)
    async with session_maker() as db:
        assert not (await db.execute(select(ShowcaseCursor))).all()
    _off(monkeypatch)
    out = await showcase.refresh_activity(now=NOW)
    assert out["caught_up"] and out["calls"] == 2 and "without_history" not in out


async def test_a_source_with_a_cursor_never_asks_old_calls(team, monkeypatch):
    with monkeypatch.context() as m:
        _off(m)
        await showcase.refresh_activity(now=NOW)
    async with server(monkeypatch, FAILURES["error"]) as asked:
        assert (await showcase.refresh_activity(now=NOW))["caught_up"]
    assert not asked
