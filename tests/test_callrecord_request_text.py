"""`callrecord.request_text` holds what a customer asked: its migration (0178), and that no list, feed
or admin page reads it."""

from __future__ import annotations

import asyncio
import importlib
import io
from datetime import timedelta

import pytest
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, InvalidRequestError
from sqlalchemy.orm import undefer

from treg import audit
from treg.application import call_record_partitions as partitions
from treg.application import evidence_retention
from treg.config import get_settings
from treg.domain.governance import call_object_cutoffs, call_removals
from treg.infra import db
from treg.maintenance import _alembic_config
from treg.models import CallRecord
from treg.timeutil import utcnow_naive
from tests.test_alembic_baseline import _drop_everything, _upgrade_to

ASKED = "email=somebody%40example.test"


@pytest.fixture
async def asked(clients, monkeypatch) -> tuple[int, int]:
    """(team, call id) of calls and a failed call that all carry a request."""
    monkeypatch.setattr(get_settings(), "admin_token", "sa-token")
    monkeypatch.setattr(get_settings(), "archive_object_store_bucket", "")
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with db.session_maker() as session:
        rows = [CallRecord(org_id=org_id, user_email="member@example.test", tool_name="echo", path="https://api.example.test",
                           call_ref=f"ref-{n}", endpoint_id="a.b", provider="a", request_text=ASKED, **fields)
                for n, fields in enumerate([
                    {"method": "GET", "status_code": 200, "credential_tier": "platform"},
                    {"method": "GET", "status_code": 500, "error_request": "GET /", "error_response": "no"},
                    {"method": "GRANT", "status_code": 200, "kind": "local_run"},
                    {"method": "POST", "status_code": 200, "credential_tier": "routed", "served_call_ref": "ref-3:r1",
                     "served_content_hash": "0" * 64}])]
        session.add_all(rows)
        await session.commit()
        return org_id, rows[0].id


async def test_no_page_shows_what_a_call_asked_and_only_a_result_reads_it(clients, asked):
    org_id, call_id = asked
    """A result needs to know whether the call is kept as an object; no other page asks."""
    selects: list[tuple[str, str]] = []

    def seen(conn, cursor, statement, *_):
        selects.append((path, statement))

    event.listen(Engine, "before_cursor_execute", seen)
    try:
        for path in ("/calls", f"/calls/{call_id}/result", "/calls/ref-0/result", "/calls/ref-3/result", "/calls/ref-0",
                     "/activity", "/runs", "/admin/stats", f"/admin/orgs/{org_id}", "/admin/calls",
                     "/admin/errors", "/admin/daily", "/admin/archive", "/admin/archive/keys?endpoint_id=a.b"):
            headers = {"X-Treg-Token": "sa-token"} if path.startswith("/admin") else {}
            answer = await clients.get(path, headers=headers)
            assert answer.status_code == 200, (path, answer.text)
            assert "somebody" not in answer.text and "request_text" not in answer.text, path
    finally:
        event.remove(Engine, "before_cursor_execute", seen)
    assert any("FROM callrecord" in s for _, s in selects)
    assert {p for p, s in selects if "request_text" in s} == {
        f"/calls/{call_id}/result", "/calls/ref-0/result", "/calls/ref-3/result"}


async def test_a_read_must_ask_for_the_request(asked):
    query = select(CallRecord).where(CallRecord.id == asked[1])
    async with db.session_maker() as session:
        call = (await session.execute(query)).scalar_one()
        with pytest.raises(InvalidRequestError):
            _ = call.request_text
        assert "request_text" not in call.model_dump()
    async with db.session_maker() as session:
        call = (await session.execute(query.options(undefer(CallRecord.request_text)))).scalar_one()
        assert call.request_text == ASKED


@pytest.mark.parametrize("asked_text", [None, "", ASKED])
async def test_the_audit_writer_keeps_empty_apart_from_none(clients, asked_text):
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    audit.record_call(org_id=org_id, user_email="a", tool_name="echo", method="GET", path="/", status_code=200, telemetry={
        "call_ref": "written", **({} if asked_text is None else {"request_text": asked_text})})
    await audit.drain()
    async with db.session_maker() as session:
        assert (await session.execute(select(CallRecord.request_text).where(
            CallRecord.call_ref == "written"))).scalar_one() == asked_text


# --- an erasure --------------------------------------------------------------------------------


HASHES = {"archive_key_hash": "k", "archive_content_hash": "c", "served_content_hash": "s"}
_LEFT = ("SELECT call_ref, request_text, archive_key_hash, archive_content_hash, served_content_hash "
         "FROM {} WHERE call_ref LIKE 'e-%' ORDER BY call_ref")


@pytest.mark.parametrize("how, kept", [("removal", False), ("cutoff", False), ("later cutoff", True)])
async def test_a_row_written_after_the_erasure_brings_nothing_back(clients, how, kept):
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    called_at = utcnow_naive()
    async with db.session_maker() as session:
        if how == "removal":
            await call_removals.record_calls(session, org_id, unlinked=["written"], trimmed=[])
        else:
            before = called_at + timedelta(seconds=1 if how == "cutoff" else -1)
            await call_object_cutoffs.erase_before(session, org_id, before, again_at=before)
        await session.commit()
    for ref in ("written", "old-way"):
        audit.record_call(org_id=org_id, user_email="a", tool_name="echo", method="GET", path="/", status_code=200,
                          called_at=called_at, telemetry={
                              "call_ref": ref, **HASHES, **({"request_text": ASKED} if ref == "written" else {})})
    await audit.drain()
    async with db.session_maker() as session:
        rows = {ref: parts for ref, *parts in (await session.execute(select(
            CallRecord.call_ref, CallRecord.request_text, CallRecord.archive_key_hash, CallRecord.archive_content_hash,
            CallRecord.served_content_hash))).all()}
    assert rows == {"written": [ASKED, "k", "c", "s"] if kept else [None] * 4, "old-way": [None, "k", "c", "s"]}


async def _erase(org_id: int) -> None:
    async with db.session_maker() as session:
        await evidence_retention.erase_for_calls(
            session, org_id, evidence=["e-evidence"], unlink=["e-unlinked", "e-empty", "e-both"], trim=["e-both", "e-trimmed"])
        await session.commit()


async def _store_calls(org_id: int, day=None) -> None:
    async with db.session_maker() as session:
        for ref in ("both", "empty", "evidence", "kept", "trimmed", "unlinked"):
            session.add(CallRecord(org_id=org_id, user_email="a", tool_name="echo", method="GET", path="https://a.example.test",
                                   status_code=200, call_ref=f"e-{ref}", request_text="" if ref == "empty" else ASKED,
                                   **HASHES, **({"created_at": day} if day else {})))
        await session.commit()


async def _left(table: str) -> dict[str, bool]:
    """Which calls still have their request and hashes: all of them, or none."""
    async with db.session_maker() as session:
        rows = {ref: parts for ref, *parts in (await session.execute(text(_LEFT.format(table)))).all()}
    assert all(parts in ([None] * 4, ["" if ref == "e-empty" else ASKED, "k", "c", "s"])
               for ref, parts in rows.items()), rows
    return {ref: parts[0] is not None for ref, parts in rows.items()}


ERASED = {"e-both": False, "e-empty": False, "e-evidence": True, "e-kept": True, "e-trimmed": False, "e-unlinked": False}


async def test_an_erased_call_leads_nowhere(clients):
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    await _store_calls(org_id)
    await _erase(org_id + 1)
    assert (await _left("callrecord"))["e-kept"] is True
    await _erase(org_id)
    assert await _left("callrecord") == ERASED


@pytest.mark.parametrize("state", ["pending", "detached"])
async def test_an_erasure_reaches_every_copy_with_and_without_the_column(before, state):
    """A week that lost its place before the column came, one that lost it after, and the replaced table."""
    from tests.test_call_record_drop import _hide
    without, with_it = before[-1], before[-2]
    async with db.session_maker() as session:
        await session.execute(text(f"UPDATE {without} SET org_id = 7, call_ref = 'e-unlinked', archive_key_hash = 'k'"))
        await session.execute(text("CREATE TABLE callrecord_legacy (LIKE callrecord)"))
        await session.execute(text(f"INSERT INTO callrecord_legacy SELECT * FROM {without}"))
        await session.commit()
    try:
        await _hide(without, "detached")
        await _upgrade_to("0178")
        await _store_calls(7, utcnow_naive() - timedelta(weeks=3))
        await _hide(with_it, state)
        assert await _left("callrecord") == {}
        await _erase(7)
        assert await _left(with_it) == ERASED
        async with db.session_maker() as session:
            for name in (without, "callrecord_legacy"):
                assert (await session.execute(text(
                    f"SELECT archive_key_hash FROM {name} WHERE call_ref = 'e-unlinked'"))).scalars().all() == [None]
    finally:
        async with db.session_maker() as session:
            await session.execute(text("DROP TABLE callrecord_legacy"))
            await session.commit()


# --- the migration ------------------------------------------------------------------------------


@pytest.fixture
async def before():
    """A database at 0177 with this week and the last four, and one call in each."""
    if db._engine.dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("0177")
        days = [(utcnow_naive() - timedelta(weeks=n)).date() for n in range(5)]
        await partitions.ensure(days)
        for day in days:
            await _insert_call(day)
        yield [partitions._name(partitions._week(day)) for day in days]
    finally:
        await _drop_everything()
        await db.reset_db()


async def _insert_call(day) -> None:
    async with db.session_maker() as session:
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text(
            "INSERT INTO callrecord (user_email, tool_name, method, path, status_code, kind, client, call_ref, budget_dim, "
            "budget_val, cached, created_at) VALUES ('a', 'echo', 'GET', '/', 200, 'call', '', 'old', '', '', false, :day)"),
            {"day": utcnow_naive().replace(year=day.year, month=day.month, day=day.day)})
        await session.commit()


async def _with_column() -> set[str]:
    async with db.session_maker() as session:
        return set((await session.execute(text(
            "SELECT c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "WHERE a.attname = 'request_text' AND NOT a.attisdropped"))).scalars())


async def test_the_upgrade_adds_the_column_to_every_week_and_leaves_the_rows(before):
    await _upgrade_to("0178")
    assert await _with_column() == {"callrecord", *await _weeks()}
    async with db.session_maker() as session:
        assert (await session.execute(text(
            "SELECT count(*), count(request_text) FROM callrecord"))).one() == (5, 0)
    # A week made later has it too.
    later = (utcnow_naive() + timedelta(weeks=9)).date()
    [week] = await partitions.ensure([later])
    assert week in await _with_column()
    await asyncio.to_thread(command.downgrade, _alembic_config(), "0177")
    assert await _with_column() == set()


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
@pytest.mark.parametrize("direction, verb", [("upgrade", "ADD COLUMN"), ("downgrade", "DROP COLUMN")])
def test_the_sql_can_be_written_out_without_a_database(dialect, direction, verb):
    """On PostgreSQL the lock that does not stop writers comes first."""
    revision = importlib.import_module("treg.alembic.versions.0178_callrecord_request_text")
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name=dialect, opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(revision, direction)()
    lock, alter = buffer.getvalue().find("SHARE UPDATE EXCLUSIVE"), buffer.getvalue().find(verb)
    assert alter > 0 and (0 <= lock < alter if dialect == "postgresql" else lock == -1)


async def _weeks() -> set[str]:
    async with db.session_maker() as session:
        return set((await session.execute(text(
            "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'callrecord'::regclass"))).scalars())


def test_the_revision_names_the_lock_of_the_maker_of_weeks():
    revision = importlib.import_module("treg.alembic.versions.0178_callrecord_request_text")
    assert revision._ADVISORY_KEY == partitions._ADVISORY_KEY


async def test_calls_are_written_and_read_while_the_upgrade_waits_for_a_busy_week(before, monkeypatch):
    """A vacuum of one week that does not give way: the upgrade gives up, and nobody waited behind it."""
    monkeypatch.setattr(get_settings(), "migration_lock_timeout_s", 3.0)
    async with db.session_maker() as vacuum:
        await vacuum.execute(text(f"LOCK TABLE {before[2]} IN SHARE UPDATE EXCLUSIVE MODE"))
        upgrade = asyncio.create_task(_upgrade_to("0178"))
        await _until(_waits, upgrade)
        await _insert_call(utcnow_naive().date())
        async with db.session_maker() as reader:
            await reader.execute(text("SET LOCAL lock_timeout = '1s'"))
            assert (await reader.execute(text("SELECT count(*) FROM callrecord"))).scalar() == 6
        assert not upgrade.done()
        with pytest.raises(DBAPIError, match="lock timeout"):
            await upgrade
    assert await _with_column() == set()
    await _upgrade_to("0178")
    assert before[2] in await _with_column()


async def _until(condition, upgrade) -> None:
    async with asyncio.timeout(20):
        while not await condition():
            assert not upgrade.done()
            await asyncio.sleep(0.02)


async def test_a_week_that_is_being_made_and_the_upgrade_do_not_wait_for_each_other(before, monkeypatch):
    """The maker is stopped between its read of `callrecord` and the attach. Without the lock they share the
    upgrade gets the table first, the attach waits for it, and PostgreSQL ends one of the two."""
    monkeypatch.setattr(get_settings(), "migration_lock_timeout_s", 5.0)
    week = partitions._week((utcnow_naive() + timedelta(weeks=9)).date())
    upgrades = []

    class Paused:
        def __init__(self, session):
            self.session = session

        async def execute(self, statement, *args):
            if "ATTACH PARTITION" in str(statement):
                upgrades.append(asyncio.create_task(_upgrade_to("0178")))
                await _until(_waits_for_the_maker, upgrades[0])
            return await self.session.execute(statement, *args)

    async def _waits_for_the_maker():
        async with db.session_maker() as session:
            return bool((await session.execute(text(
                "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                "WHERE d.datname = current_database() AND (l.locktype = 'advisory' AND NOT l.granted "
                "OR l.mode = 'ShareUpdateExclusiveLock' AND l.relation = 'callrecord'::regclass)"))).scalar())

    async with db.session_maker() as session:
        await partitions._attach(Paused(session), week, "callrecord")
        await session.commit()
    await upgrades[0]
    assert {"callrecord", partitions._name(week)} <= await _with_column()


async def test_a_reader_of_one_week_by_name_makes_the_upgrade_wait_again(before, monkeypatch):
    """It holds the whole table by then, so calls wait too. Its limit starts anew, and it gives up."""
    monkeypatch.setattr(get_settings(), "migration_lock_timeout_s", 2.0)

    async def holds_the_table():
        async with db.session_maker() as session:
            return bool((await session.execute(text(
                "SELECT count(*) FROM pg_locks WHERE granted AND mode = 'AccessExclusiveLock' "
                "AND relation = 'callrecord'::regclass"))).scalar())

    async with db.session_maker() as of_week, db.session_maker() as of_table:
        await of_week.execute(text(f"SELECT max(id) FROM {before[1]}"))
        await of_table.execute(text("LOCK TABLE ONLY callrecord IN ACCESS SHARE MODE"))
        upgrade = asyncio.create_task(_upgrade_to("0178"))
        await _until(_waits, upgrade)
        assert not await holds_the_table()
        await of_table.rollback()
        await _until(holds_the_table, upgrade)
        with pytest.raises(DBAPIError, match="lock timeout"):
            await upgrade
        assert await _with_column() == set()
        await _insert_call(utcnow_naive().date())
    await _upgrade_to("0178")
    assert before[1] in await _with_column()


async def _waits() -> bool:
    async with db.session_maker() as session:
        return bool((await session.execute(text(
            "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE d.datname = current_database() AND l.locktype = 'relation' AND NOT l.granted"))).scalar())


@pytest.mark.parametrize("state", ["pending", "detached"])
async def test_a_week_that_is_half_dropped_does_not_stop_the_upgrade(before, state):
    from tests.test_call_record_drop import _hide
    week = before[-1]
    await _hide(week, state)
    await _upgrade_to("0178")
    assert week not in await _with_column() and set(before[:-1]) <= await _with_column()
