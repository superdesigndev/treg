"""Retention drops whole weeks of the partitioned `callrecord` (`call_record_partitions.drop_expired`).
PostgreSQL only.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from treg import audit
from treg.application import call_record_partitions as partitions
from treg.application import evidence_retention
from treg.domain.catalog import stats
from treg.domain.governance import teams
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import db
from treg.models import (ApiKeySpendCursor, CallCharge, CallRecord, CallUsageCursor, EndpointStatCursor, EndpointStatDirty,
                         LedgerEntry, Org)
from treg.timeutil import utcnow_naive
from tests.test_alembic_baseline import _drop_everything, _upgrade_to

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
