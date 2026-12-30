"""Retention drops whole weeks of the partitioned `callrecord` (`call_record_partitions.drop_expired`).
PostgreSQL only.
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from treg import audit, worker
from treg.application import call_record_partitions as partitions
from treg.application import call_data_erasure, evidence_retention
from treg.config import get_settings
from treg.domain.catalog import stats
from treg.domain.governance import teams
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import clickhouse, db
from treg.models import (ApiKeySpendCursor, CallCharge, CallRecord, CallUsageCursor, EndpointStatCursor, EndpointStatDirty,
                         LedgerEntry, Org)
from treg.timeutil import utcnow_naive
from tests.test_alembic_baseline import _drop_everything, _upgrade_to
from tests.test_old_calls import ADMIN, _admin, needs_clickhouse

WEEKS = 5


def _monday(offset: int) -> datetime:
    day = partitions._week(utcnow_naive().date(), offset)
    return datetime(day.year, day.month, day.day)


def _name(offset: int) -> str:
    return partitions._name(_monday(offset))


async def _run(*statements: str, **params) -> None:
    async with db.session_maker() as session:
        for statement in statements:
            await session.execute(text(statement), params)
        await session.commit()


async def _scalar(sql: str, **params):
    async with db.session_maker() as session:
        return (await session.execute(text(sql), params)).scalar()


async def _calls() -> dict[int, datetime]:
    async with db.session_maker() as session:
        return {row.id: row.created_at for row in await session.execute(select(CallRecord.id, CallRecord.created_at))}


@pytest.fixture
async def five_weeks(monkeypatch):
    """A partitioned `callrecord` with a call every six hours since the Monday five weeks ago (`ref-0`,
    `ref-1`, ...). The three oldest weeks are older than 8 days whatever day it is."""
    if db._engine.dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("head")
        await partitions.ensure([_monday(-offset).date() for offset in range(WEEKS + 1)])
        async with db.session_maker() as session:
            session.add(org := Org(name="drop", slug="drop", created_at=_monday(-WEEKS)))
            await session.flush()
            org_id = org.id
            await session.execute(text("""
                INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind, client,
                                        call_ref, budget_dim, budget_val, created_at, cached, endpoint_id)
                SELECT :org_id, 'member@example.test', 'echo', 'GET', '/', 200, 'call', '', 'ref-' || n, '', '',
                       CAST(:first AS timestamp) + n * interval '6 hours', false, 'a.b'
                FROM generate_series(0, 1000) n WHERE CAST(:first AS timestamp) + n * interval '6 hours' < :now"""),
                {"org_id": org_id, "first": _monday(-WEEKS), "now": utcnow_naive() - timedelta(minutes=5)})
            await session.commit()
        monkeypatch.setattr(partitions, "DROP_PAUSE_SECONDS", 0)
        monkeypatch.setattr(get_settings(), "callrecord_retention_without_copy", True)
        yield org_id
    finally:
        await audit.drain()
        await _drop_everything()
        await db.reset_db()


async def _drop(days: int = 8) -> str | None:
    dropped, kept = await partitions.drop_expired(days)
    assert kept is None
    return dropped


async def _hide(week: str, state: str) -> None:
    """Leave the week as a run does that stopped inside the detach ("pending") or after it."""
    detach = f"ALTER TABLE callrecord DETACH PARTITION {week} CONCURRENTLY"
    async with partitions.own_connection(lock_timeout="300ms") as connection:
        if state == "detached":
            await connection.execute(text(detach))
            return
        async with db.session_maker() as reader:
            await reader.execute(text("SELECT count(*) FROM callrecord"))
            with pytest.raises(DBAPIError):
                await connection.execute(text(detach))
    assert await _scalar("SELECT bool_or(inhdetachpending) FROM pg_inherits")


@pytest.mark.parametrize("state", ["pending", "detached"])
@pytest.mark.parametrize("erase", ["calls", "team"])
async def test_an_erasure_reaches_a_week_that_is_half_dropped(five_weeks, state, erase):
    await _run("UPDATE callrecord SET path = 'https://a.example.test/secret', error_request = 'secret' "
               "WHERE call_ref = 'ref-3'")
    await _hide(_name(-5), state)
    assert await _scalar("SELECT count(*) FROM callrecord WHERE call_ref = 'ref-3'") == 0
    async with db.session_maker() as session:
        if erase == "calls":
            await evidence_retention.erase_for_calls(session, five_weeks, evidence=["ref-3"], unlink=[], trim=["ref-3"])
        else:
            await cascade_delete_org(await session.get(Org, five_weeks), session)
        await session.commit()
        left = (await session.execute(text(f"SELECT path, error_request FROM {_name(-5)} WHERE call_ref = 'ref-3'"))).all()
    assert left == ([("https://a.example.test", "<erased>")] if erase == "calls" else [])


async def test_an_erasure_and_the_deletion_of_its_team_take_turns(five_weeks, monkeypatch):
    """A deletion takes the reviews first and a half dropped week last, an erasure the other way round."""
    plan = await call_data_erasure.dry_run(five_weeks, ["ref-3"])
    await _hide(_name(-5), "detached")
    erase, begun = evidence_retention.erase_for_calls, asyncio.Event()

    async def seen(*args, **kwargs):
        begun.set()
        return await erase(*args, **kwargs)
    monkeypatch.setattr(evidence_retention, "erase_for_calls", seen)

    async def planned(*args):
        return plan
    monkeypatch.setattr(call_data_erasure, "_plan", planned)
    async with db.session_maker() as session:
        await cascade_delete_org(await session.get(Org, five_weeks), session)
        run = asyncio.create_task(call_data_erasure.execute(five_weeks, ["ref-3"], plan.fingerprint))
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1):
                await begun.wait()
        await session.commit()
    assert (await run).calls_scrubbed == 0


async def test_a_search_and_an_erasure_do_not_answer_while_a_week_is_half_dropped(five_weeks, monkeypatch):
    """They would say that its calls are not there. A drop that begins during a long search counts too."""
    await _run("UPDATE callrecord SET error_request = 'secret' WHERE call_ref = 'ref-3'")

    async def answers() -> list:
        plan = await call_data_erasure.dry_run(five_weeks, ["ref-3"])
        done = await call_data_erasure.execute(five_weeks, ["ref-3"], plan.fingerprint or "none")
        return [await call_data_erasure.find_calls(five_weeks, ["secret"], days=60), plan.to_json(), done.to_json()]
    replaced = call_data_erasure._replaced_pages

    async def after_a_detach(*args):
        await _hide(_name(-5), "pending")
        async for page in replaced(*args):
            yield page
    found = await call_data_erasure.find_calls(five_weeks, ["secret"], days=60)
    assert found["call_refs"] == ["ref-3"]
    monkeypatch.setattr(call_data_erasure, "_replaced_pages", after_a_detach)
    assert "being dropped" in (await call_data_erasure.find_calls(five_weeks, ["secret"], days=60))["error"]
    monkeypatch.setattr(call_data_erasure, "_replaced_pages", replaced)
    found, plan, done = await answers()
    assert "being dropped" in found["error"] and "call_refs" not in found
    assert [plan["errors"], done["errors"]] == [[found["error"]]] * 2 and not plan["fingerprint"]
    assert await _scalar(f"SELECT error_request FROM {_name(-5)} WHERE call_ref = 'ref-3'") == "secret"
    assert await _drop() == _name(-5)
    found, plan, done = await answers()
    assert found["call_refs"] == [] and "not found" in plan["errors"][0]


async def _whole_from() -> datetime | None:
    async with db.session_maker() as session:
        return await partitions.whole_from(session)


@contextmanager
def _statements(seen=lambda statement: None):
    """Hand every statement to `seen` before it is sent."""
    def hook(connection, cursor, statement, *args):
        seen(statement)
    event.listen(Engine, "before_cursor_execute", hook)
    try:
        yield
    finally:
        event.remove(Engine, "before_cursor_execute", hook)


class _Stopped(Exception):
    pass


async def _stop_at(step: str) -> None:
    """A run that dies as it sends the first statement with `step` in it."""
    def stop(statement):
        if step in statement:
            raise _Stopped
    with _statements(stop), pytest.raises(_Stopped):
        await _drop()


async def test_a_run_drops_the_oldest_week_whole_and_no_other(five_weeks):
    calls = await _calls()
    assert await _drop(0) is None and await _whole_from() is None
    for gone in (-5, -4, -3):
        assert await _drop() == _name(gone)
        assert await _scalar("SELECT to_regclass(:name)", name=_name(gone)) is None
        assert await _whole_from() == _monday(gone + 1)
        assert await _calls() == {i: at for i, at in calls.items() if at >= _monday(gone + 1)}


async def test_a_week_stays_while_retention_covers_one_of_its_days(five_weeks, monkeypatch):
    sunday = _monday(-1) + timedelta(days=6, hours=23, minutes=59)
    monkeypatch.setattr(partitions, "utcnow_naive", lambda: sunday)      # 14 days: from a Sunday on
    assert [await _drop(14) for _ in range(3)] == [_name(-5), _name(-4), None]
    monkeypatch.setattr(partitions, "utcnow_naive", lambda: sunday + timedelta(minutes=1))
    assert await _drop(14) == _name(-3)


async def test_the_files_go_a_few_at_a_time(five_weeks, monkeypatch):
    """The detach, each index that goes first and the table are statements of their own, with a pause after each
    but the last."""
    indexes = await _scalar("SELECT count(*) FROM pg_index WHERE indrelid = to_regclass(:name)", name=_name(-5))
    steps = []

    async def pause(seconds):
        steps.append("pause")
    monkeypatch.setattr(partitions.asyncio, "sleep", pause)
    with _statements(lambda sql: steps.append(sql.split(_name(-5))[0].strip()) if sql.startswith(("ALTER", "DROP")) else None):
        assert await _drop() == _name(-5)
    assert steps[:2] == ["ALTER TABLE callrecord DETACH PARTITION", "pause"] and steps[-1] == "DROP TABLE"
    assert indexes > 5 and steps[2:-1] == ["DROP INDEX", "pause"] * (indexes - 3)


async def test_an_erasure_finds_its_rows_by_an_index_until_the_table_goes(five_weeks):
    await _stop_at("DROP TABLE")
    async with db.session_maker() as session:
        left = (await session.execute(text("SELECT substring(indexdef FROM '\\(.*') FROM pg_indexes WHERE tablename = :name"),
                                      {"name": _name(-5)})).scalars().all()
    assert sorted(left) == ["(call_ref)", "(id, created_at)", "(org_id, id)"]


async def test_the_last_step_has_a_time_limit_too(five_weeks):
    """It holds locks that erasures and team deletions wait for."""
    limits = []

    def ask(connection, cursor, statement, *args):
        if statement.startswith("DROP TABLE"):
            limits.append(connection.exec_driver_sql("SHOW statement_timeout").scalar())
    event.listen(Engine, "before_cursor_execute", ask)
    try:
        assert await _drop() == _name(-5)
    finally:
        event.remove(Engine, "before_cursor_execute", ask)
    assert limits == ["1min"]


@pytest.mark.parametrize("state", ["pending", "detached"])
@pytest.mark.parametrize("days", [0, 365])
async def test_a_drop_that_has_begun_is_finished_whatever_retention_says_now(five_weeks, state, days):
    await _stop_at("DETACH PARTITION")
    assert await _drop(days) is None        # only noted: it has not begun
    await _hide(_name(-4), "detached")                         # by hand
    await _hide(_name(-5), state)
    assert await _drop(days) == _name(-5)
    assert await _drop(days) is None
    assert await _scalar("SELECT to_regclass(:name)::text", name=_name(-4)) == _name(-4)


@pytest.mark.parametrize("state", ["pending", "detached"])
async def test_old_evidence_goes_from_a_half_dropped_week_too(five_weeks, state):
    await _run("UPDATE callrecord SET error_request = 'secret' WHERE call_ref IN ('ref-3', 'ref-30')")
    await _hide(_name(-5), state)
    evidence = f"SELECT error_request FROM {_name(-5)} WHERE call_ref = 'ref-3'"
    async with partitions.only_one_run(partitions.DROP_LOCK_KEY):       # a drop runs: the table can go at any moment
        assert (await evidence_retention.purge())["error"] is None and await _scalar(evidence) == "secret"
    out = await evidence_retention.purge()
    assert (out["error"], await _scalar(evidence)) == (None, evidence_retention.ERROR_EVIDENCE_EXPIRED)


@pytest.mark.parametrize("step", ["DETACH PARTITION", "DROP INDEX", "DROP TABLE"])
async def test_a_run_that_stops_leaves_no_unnoted_gap_and_the_next_goes_on(five_weeks, step):
    calls = await _calls()
    await _stop_at(step)
    whole, left = await _whole_from(), await _calls()
    assert whole == _monday(-4) and all(at < whole for i, at in calls.items() if i not in left)
    assert await _scalar("SELECT to_regclass(:name)::text", name=_name(-5)) == _name(-5)
    assert await _drop() == _name(-5)
    assert await _whole_from() == _monday(-4)


async def test_nobody_waits_while_a_drop_waits_for_an_open_transaction(five_weeks, monkeypatch, caplog):
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT", "2s")
    async with db.session_maker() as reader:
        await reader.execute(text("SELECT count(*) FROM callrecord"))
        run = asyncio.create_task(_drop())
        while not run.done():
            async with asyncio.timeout(1), db.session_maker() as session:
                session.add(CallRecord(org_id=five_weeks, user_email="a@example.test", tool_name="t",
                                       method="GET", path="/", status_code=200))
                await session.commit()
                assert (await session.execute(select(func.count()).select_from(CallRecord))).scalar_one() > 100
            await asyncio.sleep(0.01)
        assert await run is None and "the next run goes on" in caplog.text
        assert await _whole_from() == _monday(-4)
        assert await _scalar("SELECT inhdetachpending FROM pg_inherits WHERE inhrelid = to_regclass(:name)", name=_name(-5))
        assert await _drop() is None       # still open
    assert await _drop() == _name(-5)


@pytest.mark.parametrize("erase", ["calls", "team"])
async def test_no_week_vanishes_under_an_erasure_that_has_found_it(five_weeks, monkeypatch, erase):
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT", "300ms")
    await _stop_at("DROP TABLE")
    find, found = teams.call_record_copies, []

    async def then_a_drop_runs(session):
        weeks = await find(session)
        found.append((weeks, await _drop()))
        return weeks
    monkeypatch.setattr(teams, "call_record_copies", then_a_drop_runs)
    monkeypatch.setattr(evidence_retention, "call_record_copies", then_a_drop_runs)
    async with db.session_maker() as session:
        if erase == "calls":
            await evidence_retention.erase_for_calls(session, five_weeks, evidence=["ref-3"], unlink=[], trim=[])
        else:
            await cascade_delete_org(await session.get(Org, five_weeks), session)
        await session.commit()
    assert found == [([_name(-5)], None)]
    assert await _drop() == _name(-5)


async def test_two_runs_at_once_drop_one_week(five_weeks):
    outs = await asyncio.gather(*(_drop() for _ in range(3)))
    assert _name(-5) in outs and set(outs) <= {_name(-5), _name(-4), None}
    async with partitions.only_one_run(partitions.DROP_LOCK_KEY):
        assert await _drop() is None


def _late(offset: timedelta) -> datetime:
    return _monday(-4) + timedelta(days=1) + offset


async def _add(*rows) -> None:
    async with db.session_maker() as session:
        session.add_all(rows)
        await session.commit()


async def _a_count_behind(what: str, org_id: int) -> None:
    now = utcnow_naive()
    if what == "usage":
        await _add(CallUsageCursor(id="callrecord", cursor_id=27, history_from="2026-01-01", caught_up_at=now))
    elif what == "catalog":
        await _add(EndpointStatCursor(id="callrecord", cursor_id=27, caught_up_at=now))
    else:
        await _add(ApiKeySpendCursor(id="ledger", watermark_at=_late(-timedelta(hours=1)), history_from="2026-01-01"))
        await _add(CallCharge(call_id="ref-27", org_id=org_id, amount_micro=5, created_at=_late(-timedelta(minutes=1)))
                   if what == "queued charge" else
                   LedgerEntry(id="late", org_id=org_id, kind="settle", amount_micro=-5, call_id="ref-27",
                               created_at=_late(-timedelta(minutes=1))))


@pytest.mark.parametrize("what, says, undo", [
    ("usage", "usage rollup", "UPDATE callusagecursor SET cursor_id = 28"),
    ("catalog", "catalog stats", "UPDATE endpointstatcursor SET cursor_id = 28"),
    ("queued charge", "spend rollup", "DELETE FROM callcharge"),
    ("unread charge", "spend rollup", "UPDATE apikeyspendcursor SET watermark_at = watermark_at + interval '1 hour'"),
])
async def test_a_week_stays_whole_until_its_calls_are_counted(five_weeks, caplog, what, says, undo):
    """The oldest week holds the calls 1 to 28."""
    calls = await _calls()
    await _a_count_behind(what, five_weeks)
    dropped, kept = await partitions.drop_expired(8)
    assert dropped is None and says in kept
    assert [r.levelname for r in caplog.records if kept in r.getMessage()] == ["ERROR"]
    assert await _whole_from() is None and await _calls() == calls
    await _run(undo)
    assert await _drop() == _name(-5)


async def test_charges_of_later_days_hold_no_week_up(five_weeks):
    """There are always some that wait."""
    late = _late(timedelta())
    await _add(ApiKeySpendCursor(id="ledger", watermark_at=late, history_from="2026-01-01"),
               CallCharge(call_id="new", org_id=five_weeks, amount_micro=5, created_at=late),
               LedgerEntry(id="new", org_id=five_weeks, kind="settle", amount_micro=-5, call_id="new", created_at=late))
    assert await _drop() == _name(-5)


async def test_a_week_stays_while_a_day_of_it_waits_for_a_repair_that_can_still_come(five_weeks, monkeypatch):
    """`catalog stats` repairs the days inside its window only. Here that begins on the last day of the week. A
    later week's repair holds nothing up."""
    sunday = _monday(-4) - timedelta(days=1)
    monkeypatch.setattr(partitions, "utcnow_naive", lambda: sunday + timedelta(days=stats.WINDOW_DAYS, hours=1))
    await _add(EndpointStatCursor(id="callrecord", cursor_id=1000, caught_up_at=utcnow_naive()),
               *(EndpointStatDirty(endpoint_id="a.b", day=f"{day:%Y-%m-%d}") for day in (sunday - timedelta(days=1), sunday, _monday(-4))))
    dropped, kept = await partitions.drop_expired(8)
    assert dropped is None and "catalog stats" in kept
    await _run("DELETE FROM endpointstatdirty WHERE day = :day", day=f"{sunday:%Y-%m-%d}")
    assert await _drop() == _name(-5)


async def test_a_week_that_began_to_go_is_not_asked_about_again(five_weeks):
    await _stop_at("DROP INDEX")
    await _a_count_behind("usage", five_weeks)
    assert await _drop() == _name(-5)


async def test_a_week_that_somebody_else_detached_is_asked_about(five_weeks):
    await _hide(_name(-5), "detached")
    await _a_count_behind("usage", five_weeks)
    assert (await partitions.drop_expired(8))[0] is None
    await _run("DELETE FROM callusagecursor")
    assert await _drop() == _name(-5) and await _whole_from() == _monday(-4)


_databases = itertools.count()


@pytest.fixture
async def compared(five_weeks, monkeypatch):
    """Retention is on, and the operator's ClickHouse has compared nothing yet -> a function that adds what a
    comparison of a day of the oldest week (0 is its Monday) said."""
    name, url = f"daycheck_{os.getpid()}_{next(_databases)}", urlsplit(ADMIN)
    _admin(f"CREATE DATABASE {name}")
    _admin("CREATE TABLE day_check (day Date, seen_at DateTime64(3, 'UTC'), checked_at DateTime64(3, 'UTC') DEFAULT now64(3), "
           "replica_rows UInt64, clickhouse_rows UInt64, result String) ENGINE = MergeTree ORDER BY (day, checked_at)", name)
    _admin(f"CREATE USER {name} IDENTIFIED BY 'reader' DEFAULT DATABASE {name} SETTINGS readonly = 2")
    _admin(f"GRANT SELECT ON {name}.* TO {name}")
    for key, value in {"old_calls_url": f"{url.scheme}://{url.hostname}:{url.port}", "old_calls_user": name,
                       "old_calls_password": "reader", "old_calls_after_days": 2,
                       "callrecord_retention_days": 8, "callrecord_retention_without_copy": False}.items():
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(clickhouse, "JOB_RETRY_S", 0)

    def add(*days: int, result: str = "equal", seen: str = "2026-01-02 00:00:00", checked: str = "2026-01-02 00:00:00"):
        for day in days:
            _admin("INSERT INTO day_check (day, seen_at, checked_at, result) VALUES "
                   f"('{_monday(-5) + timedelta(days=day):%Y-%m-%d}', '{seen}', '{checked}', '{result}')", name)
    yield add
    _admin(f"DROP USER {name}")
    _admin(f"DROP DATABASE {name}")


@needs_clickhouse
async def test_a_week_goes_only_when_every_day_of_it_is_equal_in_clickhouse(compared, caplog):
    calls = await _calls()
    compared(0, 1, 2, 3, 4, 5)
    out = await partitions.maintain()
    assert out["dropped"] is None and f"{_monday(-5) + timedelta(days=6):%Y-%m-%d}: nothing" in out["kept"]
    assert [r.levelname for r in caplog.records if out["kept"] in r.getMessage()] == ["ERROR"]
    assert await _whole_from() is None and await _calls() == calls
    compared(6)
    out = await partitions.maintain()       # the Monday after it could not be compared any more without the week
    assert out["dropped"] is None and f"{_monday(-4):%Y-%m-%d}: nothing" in out["kept"]
    compared(7)
    out = await partitions.maintain()
    assert (out["dropped"], out["kept"]) == (_name(-5), None)
    out = await partitions.maintain()                          # of the next week no more is known
    assert out["dropped"] is None and f"{_monday(-4) + timedelta(days=1):%Y-%m-%d}: nothing" in out["kept"]


@needs_clickhouse
async def test_a_day_that_is_asked_for_again_meanwhile_keeps_the_week(compared):
    """The first answer was `equal`; then the note waited for a lock."""
    compared(*range(8))
    calls = await _calls()

    def ask_again(statement):
        if statement.startswith("COMMENT ON"):
            compared(3, result="not compared yet, asked for by hand", seen="2026-01-03 00:00:00")
    with _statements(ask_again):
        out = await partitions.maintain()
    assert out["dropped"] is None and "asked for by hand" in out["kept"]
    assert await _calls() == calls
    compared(3, seen="2026-01-04 00:00:00")
    assert (await partitions.maintain())["dropped"] == _name(-5)


@needs_clickhouse
@pytest.mark.parametrize("result", ["not compared yet", "equal, but calls of this day may still change", "Equal", "",
                                    "SYNC FAULT: 1 missing here"])
async def test_only_equal_is_equal_and_only_the_newest_row_counts(compared, result):
    compared(*range(8))
    compared(3, result=result, seen="2026-01-03 00:00:00", checked="2026-01-01 00:00:00")
    assert result in (await partitions.maintain())["kept"]
    compared(3, seen="2026-01-03 00:00:00", checked="2026-01-04 00:00:00")
    assert (await partitions.maintain())["dropped"] == _name(-5)


@needs_clickhouse
@pytest.mark.parametrize("empty", [2, 7])
async def test_a_day_without_calls_needs_no_comparison(compared, empty):
    await _run("DELETE FROM callrecord WHERE created_at >= :since AND created_at < :until",
               since=_monday(-5) + timedelta(days=empty), until=_monday(-5) + timedelta(days=empty + 1))
    compared(*set(range(8)) - {empty})
    compared(empty, result="no rows on either side")
    assert (await partitions.maintain())["dropped"] == _name(-5)


@needs_clickhouse
async def test_a_day_that_cannot_be_searched_in_time_counts_as_one_with_calls(compared, monkeypatch):
    """Its week is large. Here the Sunday has no call, and the search for one takes long."""
    compared(*range(6), 7)
    week = _monday(-5).date()
    await _run("DELETE FROM callrecord WHERE created_at >= :since AND created_at < :until",
               since=_monday(-5) + timedelta(days=6), until=_monday(-4))
    await _run("CREATE VIEW slow AS SELECT c.* FROM callrecord c WHERE pg_sleep(0.1) IS NOT NULL")
    try:
        assert await partitions._uncompared(db.session_maker, _name(-5), week) is None
        monkeypatch.setattr(partitions, "LOOK_TIMEOUT", "300ms")
        assert f"{week + timedelta(days=6)}: nothing" in await partitions._uncompared(db.session_maker, "slow", week)
    finally:
        await _run("DROP VIEW slow")


async def test_a_clickhouse_that_does_not_answer_keeps_the_week(five_weeks, monkeypatch):
    for key, value in {"old_calls_url": "http://127.0.0.1:1", "old_calls_user": "a", "old_calls_after_days": 2,
                       "callrecord_retention_days": 8}.items():
        monkeypatch.setattr(get_settings(), key, value)          # that calls may be lost says nothing here
    monkeypatch.setattr(clickhouse, "JOB_RETRY_S", 0)
    out = await partitions.maintain()
    assert out["dropped"] is None and "ClickHouse did not say" in out["kept"] and await _whole_from() is None


@needs_clickhouse
async def test_a_week_that_began_to_go_needs_no_answer(compared, monkeypatch):
    """The comparison finds the day empty by then."""
    compared(*range(8))
    await _stop_at("DROP INDEX")
    compared(0, result="SYNC FAULT: 4 that PostgreSQL no longer has", seen="2026-01-03 00:00:00")
    assert (await partitions.maintain())["dropped"] == _name(-5)


async def test_without_clickhouse_a_setting_must_say_that_calls_may_be_lost(five_weeks, monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "callrecord_retention_days", 8)
    monkeypatch.setattr(get_settings(), "callrecord_retention_without_copy", False)
    args = argparse.Namespace(max_rows=10_000)
    assert await worker._usage_rollup(args) == 1                 # the fold ran all the same
    assert '"caught_up": true' in capsys.readouterr().out
    assert await worker._admin_callrecord_partitions(args) == 1
    assert _name(-5) in await _scalar("SELECT string_agg(inhrelid::regclass::text, ',') FROM pg_inherits")
    monkeypatch.setattr(get_settings(), "callrecord_retention_without_copy", True)
    assert await worker._usage_rollup(args) == 0
    assert await _whole_from() == _monday(-4)
