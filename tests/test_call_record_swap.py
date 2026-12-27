"""The swap: the partitioned table takes the name `callrecord` (alembic 0169).

The PostgreSQL cases run against a real server (`TREG_TEST_DB_URL`, the Postgres CI job): the swap
keeps ids, cursors, grants and concurrent audit writes; a large table is swapped only after its
history was copied, recently; the lock waits for long statements without queuing inserts; week
partitions are created without waiting for a writer and dropped by the retention setting.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import threading
import time
from datetime import date, datetime, timedelta
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import load_only

from treg import audit, maintenance
from treg.application import call_record_partitions as partitions
from treg.application import evidence_retention, old_calls
from treg.config import get_settings
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import db
from treg.models import CallRecord, EndpointRefusalHour, CallUsageCursor, Org, TeamConfigVersion
from treg.timeutil import utcnow_naive
from tests.test_alembic_baseline import _drop_everything, _upgrade_to

swap = import_module("treg.alembic.versions.0169_call_record_swap")
INT4_MAX = 2_147_483_647

_ROWS = text("""
    INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind, client,
                            call_ref, budget_dim, budget_val, created_at, cached)
    SELECT :org_id, 'member@example.test', 'echo', 'GET', '/', 200, 'call', '', 'ref-' || n, '', '',
           CAST(:newest AS timestamp) - (:count - n) * CAST(:step AS interval), false
    FROM generate_series(1, :count) AS n
""")


_TEAM = text("""
    INSERT INTO org (name, slug, suspended, demo, public_demo, balance_micro, autotopup_enabled,
                     autotopup_threshold_micro, autotopup_amount_micro, autotopup_monthly_cap_micro,
                     autotopup_failures, primary_dim, daily_cap_micro, platform_overflow_disabled, created_at)
    VALUES (:slug, :slug, false, false, false, 0, false, 0, 0, 0, 0, 'customer', 0, false, now())
    RETURNING id
""")


async def insert_team(session, slug: str) -> int:
    """A team in a database at an old revision, which lacks the columns the `Org` model gained since."""
    return (await session.execute(_TEAM, {"slug": slug})).scalar_one()


async def get_team(session, org_id: int) -> Org:
    """The team to delete, read without the columns this revision may lack."""
    return await session.get(Org, org_id, options=[load_only(Org.id)])


async def add_later_team_tables(session) -> None:
    """The team tables newer than this schema, which today's team deletion also clears."""
    connection = await session.connection()
    for model in (EndpointRefusalHour, TeamConfigVersion):
        await connection.run_sync(model.__table__.create)


async def _swap_in_process() -> None:
    """Run 0169 here, not through Alembic's own loader, so a test can change its constants."""
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            swap.upgrade()

    await _upgrade_to("0168")
    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()
    await db._engine.dispose()   # as after a deploy: no connection outlives the swap


async def _scalar(sql: str, **params):
    async with db.session_maker() as session:
        return (await session.execute(text(sql), params)).scalar()


@pytest.fixture
async def before_swap(monkeypatch):
    """A database at 0164 with one team and 40 calls, one per hour, the newest a minute old."""
    if db._engine.dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("0164")
        async with db.session_maker() as session:
            org_id = await insert_team(session, "swap")
            await session.execute(_ROWS, {"org_id": org_id, "count": 40, "step": timedelta(hours=1),
                                          "newest": utcnow_naive() - timedelta(minutes=1)})
            await session.commit()
        yield org_id
    finally:
        await audit.drain()
        await _drop_everything()
        await db.reset_db()


async def test_swap_keeps_every_id_and_lets_ids_pass_32_bits(before_swap):
    reader = f"callrecord_reader_{os.getpid()}"   # a role belongs to every database of the server
    async with db.session_maker() as session:
        await session.execute(text(f"DROP ROLE IF EXISTS {reader}"))
        await session.execute(text(f"CREATE ROLE {reader}"))
        await session.execute(text(f"GRANT SELECT (id, endpoint_id) ON callrecord TO {reader}"))
        await session.execute(text(f"GRANT SELECT (tool_name) ON callrecord TO {reader} WITH GRANT OPTION"))
        # A table made from now on, the partitioned one too, would be readable whole.
        await session.execute(text(f"ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO {reader}"))
        await session.commit()
    try:
        await _upgrade_to("head")

        assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"
        assert await _scalar("SELECT count(*) FROM callrecord_legacy") == 40
        async with db.session_maker() as session:
            assert (await session.execute(select(CallRecord.id).order_by(CallRecord.id))).scalars().all() \
                == list(range(1, 41))
            names = set((await session.execute(text(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = 'callrecord'::regclass"))).scalars())
            assert names == {index.name for index in CallRecord.__table__.indexes} | {"callrecord_pkey"}
            assert (await session.execute(text(
                f"SELECT has_column_privilege('{reader}', 'callrecord', 'endpoint_id', 'SELECT')"
                f" AND has_column_privilege('{reader}', 'callrecord', 'tool_name', 'SELECT WITH GRANT OPTION')"
                f" AND NOT has_column_privilege('{reader}', 'callrecord', 'id', 'SELECT WITH GRANT OPTION')"
                f" AND NOT has_column_privilege('{reader}', 'callrecord', 'user_email', 'SELECT')"
            ))).scalar_one()

            # The id continues from the old table's sequence, then passes the 32-bit range.
            session.add(next_row := CallRecord(user_email="a@example.test", tool_name="echo",
                                               method="GET", path="/", status_code=200))
            await session.flush()
            assert next_row.id == 41
            await session.execute(text(
                "SELECT setval(pg_get_serial_sequence('callrecord', 'id'), :value)"), {"value": INT4_MAX})
            session.add(wide := CallRecord(user_email="a@example.test", tool_name="echo",
                                           method="GET", path="/", status_code=200))
            session.add(CallUsageCursor(id="callrecord", cursor_id=INT4_MAX + 1, history_from="2026-01-01"))
            await session.commit()
            assert wide.id == INT4_MAX + 1
            assert (await session.get(CallRecord, INT4_MAX + 1)).tool_name == "echo"
    finally:
        async with db.session_maker() as session:
            await session.execute(text(f"DROP OWNED BY {reader}"))
            await session.execute(text(f"DROP ROLE {reader}"))
            await session.commit()


async def test_audit_rows_written_during_the_swap_all_land_in_the_new_table(before_swap):
    """The writer's connection prepared its INSERT against the old table. The INSERT returns
    nothing, so the id's change of type under it cannot refuse it, and every row lands."""
    written = 0
    upgrade = asyncio.create_task(_upgrade_to("head"))
    while not upgrade.done():
        audit.record_call(org_id=before_swap, user_email="w@example.test", tool_name="during-swap",
                          method="GET", path="/", status_code=200)
        written += 1
        await asyncio.sleep(0.002)
    await upgrade
    for _ in range(50):
        audit.record_call(org_id=before_swap, user_email="w@example.test", tool_name="during-swap",
                          method="GET", path="/", status_code=200)
        written += 1
    await audit.drain()

    assert await _scalar("SELECT count(*) FROM callrecord WHERE tool_name = 'during-swap'") == written
    assert await _scalar("SELECT count(*) FROM callrecord") == 40 + written


async def test_every_pooled_writer_connection_lands_its_first_row_after_the_swap(before_swap, caplog):
    """Each pooled background connection prepared the audit INSERT against the old table. Behind a
    transaction pooler that statement lives on, one per query text, after the swap; it returns
    nothing, so the id's change of type cannot refuse it. Writers on several such connections at
    once land every row, and none is logged as dropped."""
    writers = 6
    fields = dict(org_id=before_swap, user_email="w@example.test", tool_name="stale-plan",
                  method="GET", path="/", status_code=200)

    async def open_connections() -> None:
        # Each session holds its connection until all are open, so the pool holds `writers`.
        opened = asyncio.Barrier(writers)

        async def hold() -> None:
            async with db.background_session_maker() as session:
                await session.execute(text("SELECT 1"))
                await opened.wait()

        await asyncio.gather(*(hold() for _ in range(writers)))

    async def write_on_held_connections() -> list[bool]:
        await open_connections()
        # All at once: each writer takes one of the idle connections, none waits for another.
        return await asyncio.gather(*(audit._write_batch([(CallRecord, dict(fields))])
                                      for _ in range(writers)))

    # Before the swap: each of the pool's connections prepares the INSERT.
    assert await write_on_held_connections() == [True] * writers
    assert db._background_engine.pool.checkedin() >= writers

    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"

    caplog.clear()
    assert await write_on_held_connections() == [True] * writers
    assert "audit write dropped" not in caplog.text
    assert await _scalar("SELECT count(*) FROM callrecord WHERE tool_name = 'stale-plan'") == 2 * writers


async def test_a_large_table_is_not_swapped_until_its_history_was_copied(before_swap, monkeypatch):
    """Readers count "today" and rebuild recent windows from call records, so a large table must
    not start with only its newest rows. Nothing changes until the copy reaches back far enough."""
    monkeypatch.setattr(swap, "_INLINE_IDS", 10)
    with pytest.raises(RuntimeError, match="callrecord-backfill"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"

    # One day of 40 hourly rows is copied; the swap asks for more than that.
    copied = await partitions.backfill(1, batch_rows=10, pause=0)
    assert copied["phase"] == "before_swap" and copied["done"] is True
    with pytest.raises(RuntimeError, match="the copy lacks those up to"):
        await _swap_in_process()

    # Reaching the first row is enough, however young that row is.
    await partitions.backfill(35, batch_rows=10, pause=0)
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 40
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def test_rows_written_or_changed_after_the_copy_reach_the_new_table(before_swap, monkeypatch):
    """Between the copy and the swap the old table is still live: new calls arrive, an async call
    gets its verdict, and a team is deleted."""
    monkeypatch.setattr(swap, "_INLINE_IDS", 10)
    await _upgrade_to("0168")
    assert (await partitions.backfill(35, batch_rows=10, pause=0))["copied"] == 40

    async with db.session_maker() as session:
        gone_id = await insert_team(session, "gone")
        await session.execute(_ROWS, {"org_id": gone_id, "count": 3, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()
    # A second run copies only what was written since the first.
    assert (await partitions.backfill(35, batch_rows=10, pause=0))["copied"] == 3

    async with db.session_maker() as session:
        await (await session.connection()).run_sync(_task_ends, before_swap, "ref-40")
        await session.execute(text("DELETE FROM callrecord WHERE org_id = :id"), {"id": gone_id})
        await session.execute(text("DELETE FROM org WHERE id = :id"), {"id": gone_id})
        await session.execute(_ROWS, {"org_id": before_swap, "count": 2, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()

    # Run once more just before the deploy: it clears the deleted team's copies and resyncs the
    # late verdict; the swap then covers only what came after.
    assert (await partitions.backfill(35, batch_rows=10, pause=0))["deleted_orphans"] == 3
    await _swap_in_process()
    async with db.session_maker() as session:
        assert (await session.execute(select(CallRecord.id).order_by(CallRecord.id))).scalars().all() \
            == [*range(1, 41), 44, 45]
        late = await session.get(CallRecord, 40)
        assert (late.hit, late.verdict) == (True, "valid")


async def test_downgrade_puts_a_plain_table_back_with_every_row(before_swap):
    from alembic import command
    from treg.maintenance import _alembic_config

    await _upgrade_to("head")
    async with db.session_maker() as session:
        session.add(CallRecord(user_email="a@example.test", tool_name="after-swap", method="GET",
                               path="/", status_code=200))
        await (await session.connection()).run_sync(_task_ends, before_swap, "ref-40")
        await session.commit()
    await db._engine.dispose()
    await asyncio.to_thread(command.downgrade, _alembic_config(), "0164")

    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    assert await _scalar("SELECT count(*) FROM callrecord") == 41
    assert await _late("ref-40") == (True, "valid", 77)
    assert await _scalar("SELECT to_regclass('callrecord_partitioned')") is None
    assert await _scalar("INSERT INTO callrecord (user_email, tool_name, method, path, status_code, "
                         "kind, client, call_ref, budget_dim, budget_val, created_at, cached) VALUES "
                         "('a', 'b', 'GET', '/', 200, 'call', '', '', '', '', now(), false) RETURNING id") == 42


async def test_team_deletion_clears_the_legacy_rows_and_the_table_can_be_dropped(before_swap):
    await _upgrade_to("head")
    async with db.session_maker() as session:
        org = await session.get(Org, before_swap)
        await cascade_delete_org(org, session)
        await session.commit()
    assert await _scalar("SELECT count(*) FROM callrecord_legacy") == 0
    assert await _scalar("SELECT count(*) FROM callrecord") == 0

    async with db.session_maker() as session:
        await session.execute(text("DROP TABLE callrecord_legacy"))
        await session.commit()
    # The id sequence belongs to the new table and outlives the legacy one.
    assert await _scalar("SELECT nextval(pg_get_serial_sequence('callrecord', 'id'))") == 41


async def test_week_partitions_are_created_ahead_and_dropped_by_retention(before_swap):
    await _upgrade_to("head")
    async with db.session_maker() as session:
        assert await partitions.whole_from(session) is None      # every call was copied
    today = utcnow_naive().date()
    ahead = {partitions._name(partitions._week(today, offset))
             for offset in range(partitions.WEEKS_AHEAD + 1)}
    async with db.session_maker() as session:
        assert ahead <= {name for name, _, _ in (await partitions._week_tables(session)).values()}

    old = partitions._week(today, -5)
    assert await partitions.ensure([old]) == [partitions._name(old)]
    assert await partitions.ensure([old]) == []
    async with db.session_maker() as session:
        session.add(CallRecord(user_email="a@example.test", tool_name="old", method="GET", path="/",
                               status_code=200, created_at=datetime(old.year, old.month, old.day)))
        await session.commit()

    assert {k: v for k, v in (await partitions.maintain()).items() if k != "analyzed"} \
        == {"created": [], "dropped": []}   # retention is off
    kept = await _scalar("SELECT count(*) FROM callrecord WHERE tool_name <> 'old'")
    assert await partitions.drop_expired(14) == [partitions._name(old)]
    assert await _scalar("SELECT to_regclass(:name)", name=partitions._name(old)) is None
    assert await _scalar("SELECT count(*) FROM callrecord") == kept


async def test_every_week_has_the_storage_settings_of_the_table_it_replaces(before_swap):
    """A partition does not inherit them. One week was made by a backfill of a build without them."""
    await _upgrade_to("0168")
    await partitions.ensure([utcnow_naive().date()], parent=partitions.STAGED)
    async with db.session_maker() as session:
        name = partitions._name(partitions._week(utcnow_naive().date()))
        await session.execute(text(f"ALTER TABLE {name} RESET ({', '.join(o.split(' =')[0] for o in partitions.STORAGE.split(', '))})"))
        await session.commit()
    await _upgrade_to("head")
    await partitions.ensure([partitions._week(utcnow_naive().date(), 50)])
    options = "SELECT ARRAY(SELECT unnest(reloptions) ORDER BY 1) FROM pg_class WHERE oid = {}"
    legacy = await _scalar(options.format("'callrecord_legacy'::regclass"))
    async with db.session_maker() as session:
        weeks = (await session.execute(text(options.format(
            "ANY(SELECT inhrelid FROM pg_inherits WHERE inhparent = 'callrecord'::regclass)")))).scalars().all()
    assert len(legacy) == 6 and len(weeks) > 5 and all(week == legacy for week in weeks)


async def test_retention_keeps_every_week_that_still_holds_a_day_it_covers(before_swap, monkeypatch):
    """A week goes only once its last day is out of the kept days, whatever weekday it is run on."""
    await _upgrade_to("head")
    sunday, monday = datetime(2030, 1, 20, 23, 59), datetime(2030, 1, 21)
    weeks = [date(2029, 12, 31), date(2030, 1, 9), date(2030, 1, 20)]   # any day names its week
    names = await partitions.ensure(weeks)
    assert names == ["callrecord_w20291231", "callrecord_w20300107", "callrecord_w20300114"]

    monkeypatch.setattr(partitions, "utcnow_naive", lambda: sunday)
    dropped = await partitions.drop_expired(14)          # keeps from January 6, a day of the first week
    assert not set(dropped) & set(names)
    monkeypatch.setattr(partitions, "utcnow_naive", lambda: monday)
    assert await partitions.drop_expired(14) == names[:1]


_HISTORIES = (
    "INSERT INTO apikeyspendcursor (id, watermark_at, watermark_id, history_from, recount_after_org, updated_at, "
    "caught_up_at) VALUES ('ledger', now(), '', '2026-01-01', 0, now(), now())",
    "INSERT INTO callusagecursor (id, cursor_id, history_from, updated_at, caught_up_at) "
    "VALUES ('callrecord', 40, '2026-01-01', now(), now())",
    "INSERT INTO endpointstatcursor (id, cursor_id, updated_at, caught_up_at) "
    "VALUES ('callrecord', 40, now(), now())")
_REPAIR = ("INSERT INTO endpointstatdirty (endpoint_id, day, revision, queued_at, retry_at) "
           "SELECT 'a.b', to_char(now() AT TIME ZONE 'UTC' - interval '{} days', 'YYYY-MM-DD'), 1, now(), now()")


@pytest.mark.parametrize("cursor, says", [
    ("apikeyspendcursor", "first spend history is not complete .run `treg-worker spend rollup`"),
    ("callusagecursor", "first usage history is not complete .run `treg-worker usage rollup`"),
    ("endpointstatcursor", "first catalog history is not complete .run `treg-worker catalog stats`")])
@pytest.mark.parametrize("state", ["never begun", "unfinished"])
async def test_a_history_that_needs_the_calls_left_behind_must_be_built_first(
        three_days_copied, monkeypatch, cursor, says, state):
    _old_calls_after(monkeypatch, 1)
    await _run(f"DELETE FROM {cursor}" if state == "never begun" else f"UPDATE {cursor} SET caught_up_at = NULL")
    with monkeypatch.context() as patch:
        patch.setattr(swap, "_swap", lambda *args: pytest.fail("it went on to its lock"))
        with pytest.raises(RuntimeError, match=says):
            await _swap_in_process()
    if state == "never begun":
        await _run(next(insert for insert in _HISTORIES if cursor in insert))
    else:
        await _run(f"UPDATE {cursor} SET caught_up_at = now()")
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"


async def test_a_repair_that_needs_the_calls_left_behind_must_be_made_first(three_days_copied, monkeypatch):
    """The copy is whole from two days ago on. A repair of a day since then can be made after the swap."""
    _old_calls_after(monkeypatch, 1)
    await _run(_REPAIR.format(3))
    with monkeypatch.context() as patch:
        patch.setattr(swap, "_swap", lambda *args: pytest.fail("it went on to its lock"))
        with pytest.raises(RuntimeError, match="1 catalog days before then wait for a repair"):
            await _swap_in_process()
    await _run("DELETE FROM endpointstatdirty", _REPAIR.format(2))
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"


async def test_an_unfinished_rollup_does_not_hold_up_a_swap_that_leaves_no_call_behind(before_swap):
    await _upgrade_to("0168")
    await _run("INSERT INTO apikeyspendcursor (id, watermark_at, watermark_id, history_from, recount_after_org, "
               "updated_at) VALUES ('ledger', now(), '', '2026-01-01', 0, now())", _REPAIR.format(1))
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"


@pytest.mark.parametrize("old_calls_on", [True, False])
async def test_retention_takes_nothing_off_the_history_that_must_be_copied(before_swap, monkeypatch, old_calls_on):
    """It has dropped nothing from the plain table yet, so a call it would drop later is still read here."""
    monkeypatch.setattr(swap, "_INLINE_IDS", 10)
    await _upgrade_to("0168")
    async with db.session_maker() as session:   # one call a day, so 40 days
        await session.execute(text(
            "UPDATE callrecord SET created_at = CAST(:now AS timestamp) - (40 - id) * interval '1 day'"),
            {"now": utcnow_naive() - timedelta(minutes=1)})
        await session.commit()
    await _run(*_HISTORIES)
    await partitions.backfill(14, batch_rows=1, pause=0)
    if old_calls_on:
        _old_calls_after(monkeypatch, 20)
    monkeypatch.setattr(get_settings(), "callrecord_retention_days", 14)
    with pytest.raises(RuntimeError, match=f"N of at least {22 if old_calls_on else 41}"):
        await _swap_in_process()
    await partitions.backfill(22 if old_calls_on else 41, batch_rows=1, pause=0)
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"


async def _run(*statements: str) -> None:
    async with db.session_maker() as session:
        for statement in statements:
            await session.execute(text(statement))
        await session.commit()


async def test_the_swap_refuses_a_table_that_lacks_an_index(before_swap):
    """Copied with fewer indexes, for speed: each must be back, on every partition, before the swap."""
    await _upgrade_to("0168")
    assert (await partitions.backfill(35, pause=0))["done"]
    index = "ix_callrecord_partitioned_call_ref"
    definition = await _scalar("SELECT pg_get_indexdef(to_regclass(:name))", name=index)
    await _run(f"DROP INDEX {index}")
    with pytest.raises(RuntimeError, match=r"missing \['CREATE INDEX ON USING btree \(call_ref\)'\]"):
        await _swap_in_process()
    await _run(definition)                     # on the parent alone
    with pytest.raises(RuntimeError, match=rf"not valid \['{index}'\]"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    weeks = (await _weeks())
    for week in weeks:
        await _run(definition.replace(f"INDEX {index} ON ONLY", f"INDEX {week}_ref ON")
                   .replace("callrecord_partitioned ", f"{week} "), f"ALTER INDEX {index} ATTACH PARTITION {week}_ref")
    await _run(f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{weeks[0]}_ref'::regclass")
    with pytest.raises(RuntimeError, match=rf"not valid \['{weeks[0]}_ref'\]"):
        await _swap_in_process()
    await _run(f"UPDATE pg_index SET indisvalid = true WHERE indexrelid = '{weeks[0]}_ref'::regclass")
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def _weeks() -> list[str]:
    async with db.session_maker() as session:
        return sorted(name for name, _, _ in (await partitions._week_tables(session, partitions.STAGED)).values())


async def test_a_new_partition_does_not_wait_for_an_open_audit_insert(before_swap):
    await _upgrade_to("head")
    far = partitions._week(utcnow_naive().date(), 100)
    async with db.session_maker() as writer:
        writer.add(CallRecord(user_email="a@example.test", tool_name="open", method="GET", path="/",
                              status_code=200))
        await writer.flush()   # holds its lock on `callrecord` until the block ends
        assert await asyncio.wait_for(partitions.ensure([far]), timeout=2) == [partitions._name(far)]
        await writer.commit()


async def test_a_row_that_commits_late_is_in_the_new_table(before_swap, monkeypatch):
    """A writer got its id, then waits; more ids than the overlap commit above it. The swap waits
    for the writer before it trusts an id, so its row is not left behind in the old table."""
    await _upgrade_to("0168")
    one = {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1), "newest": utcnow_naive()}
    async with db.session_maker() as late:
        await late.execute(_ROWS, one)
        async with db.session_maker() as session:
            await session.execute(_ROWS, {**one, "count": 30})
            await session.commit()
        monkeypatch.setattr(swap, "_QUIET_WAIT_S", 0.5)
        with pytest.raises(RuntimeError, match="kept a transaction open"):
            await _swap_in_process()
        assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
        assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0

        monkeypatch.setattr(swap, "_QUIET_WAIT_S", 30.0)
        upgrade = asyncio.create_task(_swap_in_process())
        await asyncio.sleep(1)
        assert not upgrade.done()
        await late.commit()
    await upgrade
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"
    assert await _scalar("SELECT count(*) FROM callrecord WHERE id = 41") == 1
    assert await _scalar("SELECT count(*) FROM callrecord") == 71


async def test_the_swap_lets_its_lock_go_when_too_many_rows_came_in(before_swap, monkeypatch):
    """More rows than `_MAX_TAIL_IDS` were written between the catch-up and the lock. Copying them
    under it would stall every insert, so the swap lets go, catches up and tries again."""
    monkeypatch.setattr(swap, "_MAX_TAIL_IDS", 5, raising=False)
    monkeypatch.setattr(swap, "_wait_until_quiet", lambda *args: time.sleep(0.1))
    real_try, tried = swap._swap_under_lock, []

    def rows_land_before_the_lock(bind, columns, reached, copied, *args):
        if not tried:
            bind.execute(_ROWS, {"org_id": before_swap, "count": 50, "step": timedelta(milliseconds=1),
                                 "newest": utcnow_naive()})
        tried.append((copied, real_try(bind, columns, reached, copied, *args)))
        return tried[-1][1]
    monkeypatch.setattr(swap, "_swap_under_lock", rows_land_before_the_lock)
    await _swap_in_process()
    assert tried == [(40, swap._TOO_MUCH), (90, None)]     # the 50 were copied before the second lock
    assert await _scalar("SELECT count(*) FROM callrecord") == 90


async def _rows(org_id: int, count: int) -> None:
    async with db.session_maker() as session:
        await session.execute(_ROWS, {"org_id": org_id, "count": count, "step": timedelta(milliseconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()


def _before_the_lock(monkeypatch, first_time) -> list[bool]:
    """Run `first_time()` just before the first attempt asks for its locks; whether each attempt did it."""
    real_attempt, results = swap._swap_under_lock, []

    def attempt(*args):
        if not results:
            first_time()
        results.append((why := real_attempt(*args)) is None)
        return why
    monkeypatch.setattr(swap, "_swap_under_lock", attempt)
    return results


def _under_the_lock(monkeypatch, *statements: str) -> None:
    """Run these with the locks held, as if the work there took longer."""
    real = swap._copy_under_lock
    monkeypatch.setattr(swap, "_copy_under_lock", lambda *args: [*real(*args), *statements])


async def test_ids_that_come_in_while_the_swap_waits_for_quiet_are_confirmed_before_the_lock(before_swap,
                                                                                             monkeypatch):
    """The range to look through under the lock grows during that wait, which can take two minutes."""
    monkeypatch.setattr(swap, "_MAX_UNCONFIRMED_IDS", 50)
    real_quiet, waits, tried, real_attempt = swap._wait_until_quiet, [], [], swap._swap_under_lock

    def rows_come_in(bind, *args):
        waits.append(1)
        if len(waits) == 1:
            bind.execute(_ROWS, {"org_id": before_swap, "count": 60, "step": timedelta(milliseconds=1),
                                 "newest": utcnow_naive()})
        real_quiet(bind, *args)

    def attempt(bind, columns, reached, copied, *args):
        tried.append(copied - reached)
        return real_attempt(bind, columns, reached, copied, *args)
    monkeypatch.setattr(swap, "_wait_until_quiet", rows_come_in)
    monkeypatch.setattr(swap, "_swap_under_lock", attempt)
    await _swap_in_process()
    assert (len(waits), tried) == (2, [0])
    assert await _scalar("SELECT count(*) FROM callrecord") == 100


async def test_the_unconfirmed_range_is_counted_again_under_the_lock(before_swap, monkeypatch):
    monkeypatch.setattr(swap, "_MAX_UNCONFIRMED_IDS", 5)
    one = {"org_id": before_swap, "count": 6, "step": timedelta(seconds=1), "newest": utcnow_naive()}
    results = _before_the_lock(monkeypatch, lambda: _OtherWriter(_ROWS, one).commit())
    await _swap_in_process()
    assert results == [False, True]
    assert await _scalar("SELECT count(*) FROM callrecord") == 46


class _Reader(threading.Thread):
    """A session of its own that reads `callrecord` all the time, and the longest it waited."""

    def __init__(self):
        super().__init__(daemon=True)
        self.longest, self.reads, self.stopped = 0.0, 0, threading.Event()
        self.start()

    def run(self):
        async def read():
            engine = create_async_engine(db._engine.url)
            async with engine.connect() as connection:
                connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
                while not self.stopped.is_set():
                    began = time.monotonic()
                    await connection.exec_driver_sql("SELECT count(*) FROM callrecord WHERE id = 1")
                    self.longest, self.reads = max(self.longest, time.monotonic() - began), self.reads + 1
                    await asyncio.sleep(0.005)
            await engine.dispose()
        asyncio.run(read())

    def stop(self) -> float:
        self.stopped.set()
        self.join(timeout=20)
        assert self.reads > 5
        return self.longest


@pytest.mark.parametrize("slow", [["PERFORM pg_sleep(30)"], ["PERFORM pg_sleep(0.05)"] * 60],
                         ids=["one slow statement", "many that add up"])
async def test_nobody_waits_longer_than_the_budget_and_the_lock_is_not_asked_for_again(before_swap, monkeypatch, slow):
    monkeypatch.setattr(swap, "_LOCK_BUDGET_S", 1.0)
    results = _before_the_lock(monkeypatch, lambda: None)
    with monkeypatch.context() as slowly:
        _under_the_lock(slowly, *slow)
        reader = _Reader()
        with pytest.raises(RuntimeError, match="held its lock for 1 s in all"):
            await _swap_in_process()
        waited = reader.stop()
    assert results == [False] and 0.8 < waited < 1.3
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def test_attempts_that_let_go_share_one_budget(before_swap, monkeypatch):
    """More comes in before each of them than may be copied under the lock."""
    monkeypatch.setattr(swap, "_LOCK_BUDGET_S", 1.0)
    monkeypatch.setattr(swap, "_MAX_TAIL_IDS", 5)
    real_attempt, real_locks, tried = swap._swap_under_lock, swap._take_locks, []

    def attempt(bind, *args):
        bind.execute(_ROWS, {"org_id": before_swap, "count": 6, "step": timedelta(milliseconds=1),
                             "newest": utcnow_naive()})
        tried.append(real_attempt(bind, *args))
        return tried[-1]
    monkeypatch.setattr(swap, "_swap_under_lock", attempt)
    monkeypatch.setattr(swap, "_take_locks", lambda: [*real_locks(), "PERFORM pg_sleep(0.3)"])
    with pytest.raises(RuntimeError, match="held its lock for 1 s in all"):
        await _swap_in_process()
    assert 2 <= len(tried) <= 4


class _SequenceReader:
    """A session that asked for the sequence's last value and keeps its transaction open."""

    def __init__(self):
        self.done, self.open = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=lambda: asyncio.run(self._hold()), daemon=True)
        self.thread.start()
        assert self.open.wait(20)

    async def _hold(self):
        engine = create_async_engine(db._engine.url)
        async with engine.connect() as connection:
            await connection.exec_driver_sql("SELECT nextval('callrecord_id_seq')")
            await connection.commit()
            await connection.exec_driver_sql("SELECT currval('callrecord_id_seq')")
            self.open.set()
            while not self.done.is_set():
                await asyncio.sleep(0.02)
        await engine.dispose()

    def end(self):
        self.done.set()
        self.thread.join(timeout=20)


class _LockWatch(threading.Thread):
    """How long, all in all, `callrecord` was locked against everybody, as `pg_locks` shows it."""

    def __init__(self):
        super().__init__(daemon=True)
        self.held, self.times, self.stopped = 0.0, 0, threading.Event()
        self.start()

    def run(self):
        async def watch():
            engine = create_async_engine(db._engine.url)
            async with engine.connect() as connection:
                connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
                table = (await connection.exec_driver_sql("SELECT 'callrecord'::regclass::oid")).scalar_one()
                before, was = time.monotonic(), False
                while not self.stopped.is_set():
                    now_held = (await connection.exec_driver_sql(
                        f"SELECT EXISTS (SELECT 1 FROM pg_locks WHERE relation = {table} AND granted "
                        "AND mode = 'AccessExclusiveLock')")).scalar_one()
                    at = time.monotonic()
                    self.held += (at - before) * was
                    self.times += now_held and not was
                    before, was = at, now_held
                    await asyncio.sleep(0.002)
            await engine.dispose()
        asyncio.run(watch())

    def stop(self) -> float:
        self.stopped.set()
        self.join(timeout=20)
        return self.held


async def test_waiting_for_the_sequence_under_the_lock_comes_off_the_budget(before_swap, monkeypatch):
    """Its reader is not seen before the lock here, as with a role that may not see other sessions."""
    monkeypatch.setattr(swap, "_LOCK_BUDGET_S", 1.0)
    monkeypatch.setattr(swap, "_QUIET_STATEMENT_S", 600.0)
    readers = []
    results = _before_the_lock(monkeypatch, lambda: readers.append(_SequenceReader()))
    await _upgrade_to("0168")
    watch = _LockWatch()
    try:
        with pytest.raises(RuntimeError, match="held its lock for 1 s in all"):
            await _swap_in_process()
    finally:
        held = watch.stop()
        for reader in readers:
            reader.end()
    assert len(results) > 5 and watch.times > 5 and not any(results)
    assert 0.3 < held < 1.2
    monkeypatch.setattr(swap, "_LOCK_BUDGET_S", 3.0)
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def test_an_open_reader_of_the_sequence_is_waited_for_before_the_lock(before_swap, monkeypatch):
    results = _before_the_lock(monkeypatch, lambda: None)
    await _upgrade_to("0168")
    reader = _SequenceReader()
    await asyncio.sleep(swap._QUIET_STATEMENT_S + 0.1)
    try:
        with monkeypatch.context() as briefly:
            briefly.setattr(swap, "_QUIET_WAIT_S", 2.0)
            briefly.setattr(swap, "_confirmed_top", lambda bind, *args: swap._top(bind))
            with pytest.raises(RuntimeError, match="callrecord or its id sequence open"):
                await _swap_in_process()
        assert results == []
    finally:
        reader.end()
    await _swap_in_process()
    assert results == [True]


async def test_a_slow_client_does_not_make_anybody_wait(before_swap, monkeypatch):
    """Each statement of the upgrade reaches the server half a second late."""
    def late(connection, cursor, statement, *args):
        if threading.current_thread() is upgrading and tried:
            time.sleep(0.5)
    upgrading, tried = threading.current_thread(), []
    real_attempt = swap._swap_under_lock

    def attempt(*args):
        tried.append(1)
        return real_attempt(*args)
    monkeypatch.setattr(swap, "_swap_under_lock", attempt)
    reader = _Reader()
    event.listen(Engine, "before_cursor_execute", late)
    event.listen(Engine, "after_cursor_execute", late)
    try:
        await _swap_in_process()
    finally:
        event.remove(Engine, "before_cursor_execute", late)
        event.remove(Engine, "after_cursor_execute", late)
        waited = reader.stop()
    assert waited < 0.5
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def test_the_swap_refuses_a_sequence_that_caches_ids(before_swap):
    async with db.session_maker() as session:
        await session.execute(text("ALTER SEQUENCE callrecord_id_seq CACHE 20"))
        await session.commit()
    with pytest.raises(RuntimeError, match="CACHE 20"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"


async def test_a_stale_backfill_is_refused_until_it_runs_again(before_swap, monkeypatch):
    """More than `_MAX_CATCH_UP_IDS` ids written since the last backfill run: the swap refuses
    at once, changing nothing, and asks for the backfill again."""
    monkeypatch.setattr(swap, "_INLINE_IDS", 10)
    monkeypatch.setattr(swap, "_MAX_CATCH_UP_IDS", 5)
    await _upgrade_to("0168")
    await partitions.backfill(35, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        await session.execute(_ROWS, {"org_id": before_swap, "count": 10, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()
    with pytest.raises(RuntimeError, match="callrecord-backfill --days N` again"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"

    await partitions.backfill(35, batch_rows=10, pause=0)
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 50


async def test_the_lock_never_stalls_inserts_behind_reports_or_a_long_transaction(before_swap):
    """A report runs 3 s at a time with short gaps, and a transaction keeps reading for 20 s.
    The swap waits for quiet without queuing, then tries its locks 50 ms at a time: inserts never
    stall for longer than about 0.2 s, and every one lands."""
    stop = asyncio.Event()

    async def reports():
        async with db._engine.connect() as connection:
            while not stop.is_set():
                await connection.execute(text(
                    "SELECT pg_sleep(3) FROM (SELECT 1 FROM callrecord LIMIT 1) AS one"))
                await connection.commit()
                await asyncio.sleep(0.05)

    async def long_transaction():
        async with db._engine.connect() as connection:
            ends = time.monotonic() + 20
            while time.monotonic() < ends:
                await connection.execute(text("SELECT count(*) FROM callrecord WHERE id < 5"))
                await asyncio.sleep(0.2)   # each statement short, the transaction long
            await connection.commit()

    readers = [asyncio.create_task(reports()), asyncio.create_task(long_transaction())]
    await asyncio.sleep(1.0)
    upgrade = asyncio.create_task(_upgrade_to("head"))
    slowest, written = 0.0, 0
    try:
        while not upgrade.done():
            started = time.monotonic()
            for attempt in (1, 2):   # a statement prepared before the swap fails once, as documented
                try:
                    async with db.session_maker() as session:
                        session.add(CallRecord(org_id=before_swap, user_email="w@example.test",
                                               tool_name="during", method="GET", path="/", status_code=200))
                        await session.commit()
                    break
                except DBAPIError:
                    if attempt == 2:
                        raise
            slowest, written = max(slowest, time.monotonic() - started), written + 1
            await asyncio.sleep(0.02)
        await upgrade
    finally:
        stop.set()
        await asyncio.gather(*readers, return_exceptions=True)

    # Each lock attempt waits at most 50 ms; the rest of the bound is the locked step itself and a
    # busy CI machine. A lock request that queued behind the reports would stall for seconds.
    assert slowest < 1.0 and written > 200
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"
    assert await _scalar("SELECT count(*) FROM callrecord WHERE tool_name = 'during'") == written


_STORED = text("UPDATE callrecord SET path = 'https://api.example.test/people?name=someone', "
               "params_hash = 'p', error_request = 'GET /people?name=someone', "
               "archive_key_hash = 'k', archive_content_hash = 'c', served_content_hash = 's' "
               "WHERE call_ref IN ('ref-39', 'ref-40')")
_GONE = ("https://api.example.test", None, evidence_retention.ERROR_EVIDENCE_ERASED, None, None, None, None)


async def _parts(table: str, ref: str):
    async with db.session_maker() as session:
        return tuple((await session.execute(text(
            "SELECT path, params_hash, error_request, error_response, archive_key_hash, "
            f"archive_content_hash, served_content_hash FROM {table} WHERE call_ref = :ref"),
            {"ref": ref})).one())


async def _erase(org_id: int, ref: str) -> tuple[int, int, int]:
    async with db.session_maker() as session:
        counts = await evidence_retention.erase_for_calls(
            session, org_id, evidence=[ref], unlink=[ref], trim=[ref])
        await session.commit()
    return counts


async def test_data_erased_before_the_swap_does_not_come_back_with_it(before_swap):
    """The row was copied, then erased. The swap makes the copy the table readers read."""
    async with db.session_maker() as session:
        await session.execute(_STORED)
        await session.commit()
    await _upgrade_to("0168")
    await partitions.backfill(35, batch_rows=10, pause=0)
    assert await _erase(before_swap, "ref-40") == (1, 1, 1)
    await _upgrade_to("head")
    assert await _parts("callrecord", "ref-40") == _GONE
    assert await _parts("callrecord_legacy", "ref-40") == _GONE
    assert (await _parts("callrecord", "ref-39"))[2] == "GET /people?name=someone"


async def test_an_erasure_waits_for_the_swap_to_commit_what_it_copied(before_swap, monkeypatch):
    """A row the swap copied in its own transaction is invisible to an erasure until the commit.
    The erasure waits for it, then erases the row in the table readers read."""
    async with db.session_maker() as session:
        await session.execute(_STORED)
        await session.commit()
    loop, erasures = asyncio.get_running_loop(), []

    def an_erasure_starts():
        time.sleep(0.5)            # the swap holds its locks and has copied
        erasures.append(asyncio.run_coroutine_threadsafe(_erase(before_swap, "ref-40"), loop))
    _under_the_lock(monkeypatch, "PERFORM pg_sleep(1.5)")
    results = _before_the_lock(monkeypatch, threading.Thread(target=an_erasure_starts).start)
    await _swap_in_process()
    assert results == [True]
    assert await asyncio.wrap_future(erasures[0]) == (1, 1, 1)
    assert await _parts("callrecord", "ref-40") == _GONE


def test_the_revision_names_the_locks_the_application_takes():
    from treg.domain.governance import teams

    assert swap._ERASURE_LOCK_KEY == partitions.ERASURE_LOCK_KEY
    assert swap._TEAM_DELETION_LOCK_KEY == teams.CALL_RECORD_COPY_LOCK_KEY


async def test_a_catch_up_batch_lets_an_open_team_deletion_finish_first(before_swap, monkeypatch):
    """A batch that read the live rows before an open deletion committed would put a team that is
    going into the table readers read, after the deletion's last pass."""
    async with db.session_maker() as session:
        gone_id = await insert_team(session, "gone")
        await session.execute(_ROWS, {"org_id": gone_id, "count": 5, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()
    await _upgrade_to("0168")
    # The weeks exist already: creating one would itself wait for the deletion.
    today = utcnow_naive().date()
    await partitions.ensure([today + timedelta(weeks=n) for n in range(-1, swap._WEEKS_AHEAD + 1)],
                            parent=partitions.STAGED)
    copying, loop = asyncio.Event(), asyncio.get_running_loop()
    real_batch = swap._copy_batch

    def batch_starts(*args):
        loop.call_soon_threadsafe(copying.set)
        real_batch(*args)

    async with db.session_maker() as session:
        await add_later_team_tables(session)
        await session.commit()
    async with db.session_maker() as session:
        await cascade_delete_org(await get_team(session, gone_id), session)
        # As if it began after the swap's wait for older transactions: only the lock is left.
        monkeypatch.setattr(swap, "_confirmed_top", lambda bind, reached, deadline: swap._top(bind))
        monkeypatch.setattr(swap, "_copy_batch", batch_starts)
        upgrade = asyncio.create_task(_swap_in_process())
        await asyncio.wait_for(copying.wait(), timeout=20)
        await asyncio.sleep(0.5)
        assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0
        async with db.session_maker() as erasure:   # the erasure lock is left free meanwhile
            await asyncio.wait_for(partitions.wait_for_copy_batches(erasure), timeout=5)
        await session.commit()
    await upgrade
    assert await _scalar("SELECT count(*) FROM callrecord") == 40
    assert await _scalar("SELECT count(*) FROM callrecord WHERE org_id = :id", id=gone_id) == 0


async def test_the_swap_is_refused_while_the_api_pool_goes_through_a_pooler(before_swap, monkeypatch):
    """A pooler keeps refusing a prepared statement whose result changed type, and the API pool's
    readers return `callrecord.id`."""
    monkeypatch.setattr(get_settings(), "api_database_url", "postgresql+asyncpg://pooler.example.test/treg")
    with pytest.raises(RuntimeError, match="TREG_API_DATABASE_URL"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0
    # A new database has no reader yet, so it may be built with the pooler already configured.
    async with db.session_maker() as session:
        await session.execute(text("DELETE FROM callrecord"))
        await session.commit()
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"


async def test_the_swap_finishes_while_readers_never_pause(before_swap):
    """Readers run back-to-back transactions of up to 0.3 s on `callrecord`. Each poll for quiet
    must see the sessions as they are now (the activity snapshot is cleared), so the swap finds
    its moment instead of waiting out its window."""
    stop = asyncio.Event()

    async def reader(seed: int):
        rng = random.Random(seed)
        async with db._engine.connect() as connection:
            while not stop.is_set():
                await connection.execute(text("SELECT count(*) FROM callrecord WHERE id < 5"))
                await connection.execute(text(f"SELECT pg_sleep({rng.uniform(0, 0.3):.3f})"))
                await connection.commit()

    readers = [asyncio.create_task(reader(seed)) for seed in (1, 2, 3, 4)]
    await asyncio.sleep(0.5)
    started = time.monotonic()
    try:
        await asyncio.wait_for(_upgrade_to("head"), timeout=90)
    finally:
        stop.set()
        await asyncio.gather(*readers, return_exceptions=True)
    assert time.monotonic() - started < 60
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"


async def test_partitions_cover_the_oldest_row_to_copy_whatever_its_id(before_swap):
    """An id is handed out before its row commits, and a row may carry an older timestamp than
    rows with lower ids: the partitions start at the oldest `created_at` still to copy."""
    async with db.session_maker() as session:
        await session.execute(_ROWS, {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive() - timedelta(days=95)})
        await session.commit()
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 41


def test_a_refusal_names_a_vacuum_that_holds_the_table():
    class Rows:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

    class Bind:
        def __init__(self, rows):
            self.rows = rows

        def execute(self, statement, params):
            return Rows(self.rows)

    assert swap._vacuum_note(Bind([])) == ""
    note = swap._vacuum_note(Bind([("callrecord", 4242, "scanning heap")]))
    assert "VACUUM is running (of callrecord: pid 4242, scanning heap)" in note
    assert "pg_stat_progress_vacuum" in note


async def test_the_first_row_is_copied_when_it_commits_after_the_swap_began(before_swap):
    """Nothing is copied yet and the row with the lowest id is still being written: the copy starts
    below every id, not below the lowest one it can see."""
    async with db.session_maker() as session:
        await session.execute(text("DELETE FROM callrecord"))
        await session.commit()
    await _upgrade_to("0168")
    one = {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1), "newest": utcnow_naive()}
    async with db.session_maker() as first:
        await first.execute(_ROWS, one)                # id 41
        async with db.session_maker() as session:
            await session.execute(_ROWS, {**one, "count": 5})
            await session.commit()
        upgrade = asyncio.create_task(_swap_in_process())
        for _ in range(100):                           # until it has read the ids it can see
            if await _scalar("SELECT obj_description(to_regclass('callrecord_partitioned'), 'pg_class')"):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.5)
        assert not upgrade.done()
        await first.commit()
    await upgrade
    async with db.session_maker() as session:
        assert (await session.execute(select(CallRecord.id).order_by(CallRecord.id))).scalars().all() \
            == list(range(41, 47))


async def test_the_copy_does_not_walk_ids_no_row_has(before_swap, monkeypatch):
    async with db.session_maker() as session:
        await session.execute(text("UPDATE callrecord SET id = id + 2000000000"))
        await session.execute(text("SELECT setval('callrecord_id_seq', 2000000040)"))
        await session.commit()
    real_batch, batches = swap._copy_batch, []

    def count(*args):
        batches.append(args[-1])
        assert len(batches) < 10
        real_batch(*args)
    monkeypatch.setattr(swap, "_copy_batch", count)
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


_TASK_ENDS = (
    text("INSERT INTO asynctaskrecord (call_id, org_id, provider, endpoint_id, reserved_micro, descriptor, "
         "settlement_basis, created_at, next_check_at, attempts, consecutive_failures, status, error, completed_at, "
         "hit, verdict, settled_micro) "
         "VALUES (:ref, :org_id, 'p', 'e', 0, '{}', '{}', :at, :at, 0, 0, 'settled', '', :at, true, 'valid', 77)"),
    text("UPDATE callrecord SET hit = true, verdict = 'valid', cost_charged_micro = 77 WHERE call_ref = :ref"),
)


def _task_ends(bind, org_id: int, ref: str, ago: timedelta = timedelta(0)) -> None:
    for statement in _TASK_ENDS:
        bind.execute(statement, {"ref": ref, "org_id": org_id, "at": utcnow_naive() - ago})


async def _late(ref: str):
    async with db.session_maker() as session:
        return tuple((await session.execute(text(
            "SELECT hit, verdict, cost_charged_micro FROM callrecord WHERE call_ref = :ref"), {"ref": ref})).one())


@pytest.mark.parametrize("looked_at_late_values", [True, False])
async def test_a_late_value_on_a_row_the_backfill_copied_reaches_the_new_table(before_swap, monkeypatch,
                                                                               looked_at_late_values):
    """The task of a call the backfill copied ends hours later, long after the call (it waited for a
    worker), and before the swap."""
    monkeypatch.setattr(swap, "_INLINE_IDS", 10)
    await _upgrade_to("0168")
    assert (await partitions.backfill(35, batch_rows=10, pause=0))["done"]
    note = json.loads(await _scalar("SELECT obj_description('callrecord_partitioned'::regclass, 'pg_class')"))
    ran_at = (utcnow_naive() - timedelta(hours=5)).isoformat()
    if looked_at_late_values:
        note.update(late_values_upto=ran_at)
    else:           # as an older build left it: its resync passed over the calls older than a day
        note = {"backfill_started_at": ran_at, "resynced_at": utcnow_naive().isoformat(), "resynced_upto": 40}
    async with db.session_maker() as session:
        await session.execute(text(f"COMMENT ON TABLE callrecord_partitioned IS '{json.dumps(note)}'"))
        await (await session.connection()).run_sync(_task_ends, before_swap, "ref-3", timedelta(hours=3))
        await session.execute(_ROWS, {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()
    await _swap_in_process()
    assert await _late("ref-3") == (True, "valid", 77)
    assert await _late("ref-4") == (None, None, None)
    assert await _scalar("SELECT count(*) FROM callrecord") == 41


async def test_a_late_value_landing_just_before_the_lock_reaches_the_new_table(before_swap, monkeypatch):
    results = _before_the_lock(monkeypatch, lambda: _end_tasks(before_swap, ["ref-3"]))
    await _swap_in_process()
    assert results == [True]
    assert await _late("ref-3") == (True, "valid", 77)


def _end_tasks(org_id: int, refs: list[str], ago: timedelta = timedelta(0)) -> None:
    """On a loop and a connection of its own: the revision under test blocks this one."""
    async def end():
        engine = create_async_engine(db._engine.url)
        async with engine.begin() as connection:
            for ref in refs:
                await connection.run_sync(_task_ends, org_id, ref, ago)
        await engine.dispose()
    thread = threading.Thread(target=lambda: asyncio.run(end()))
    thread.start()
    thread.join(20)


async def test_late_values_that_are_in_the_copy_are_not_looked_at_under_the_lock(before_swap, monkeypatch):
    """Many tasks ended within the time a value may still be on its way. All but one have theirs."""
    _end_tasks(before_swap, [f"ref-{n}" for n in range(1, 40)], timedelta(minutes=30))
    monkeypatch.setattr(swap, "_MAX_LATE_TASKS", 1)
    results = _before_the_lock(monkeypatch, lambda: _end_tasks(before_swap, ["ref-40"]))
    await _swap_in_process()
    assert results == [True]
    assert await _late("ref-40") == (True, "valid", 77)


async def test_too_many_late_values_are_copied_outside_the_lock(before_swap, monkeypatch):
    monkeypatch.setattr(swap, "_MAX_LATE_TASKS", 5)
    results = _before_the_lock(monkeypatch, lambda: _end_tasks(before_swap, [f"ref-{n}" for n in range(1, 11)]))
    await _swap_in_process()
    assert results == [False, True]
    assert [await _late(f"ref-{n}") for n in (1, 10, 11)] == [(True, "valid", 77)] * 2 + [(None,) * 3]


class _OtherWriter(threading.Thread):
    """A session on a loop of its own: the revision under test blocks this one. It runs `statement`,
    keeps its transaction open until `commit()`, and is gone when that returns."""

    def __init__(self, statement, params=None, **server_settings):
        super().__init__(daemon=True)
        self.statement, self.params, self.server_settings = statement, params or {}, server_settings
        self.waiting, self.asked = threading.Event(), threading.Event()
        self.start()
        assert self.waiting.wait(timeout=10)

    def run(self):
        async def write():
            engine = create_async_engine(db._engine.url, connect_args={"server_settings": self.server_settings})
            async with engine.begin() as connection:
                await connection.execute(self.statement, self.params)
                self.waiting.set()
                await asyncio.to_thread(self.asked.wait, 60)
            await engine.dispose()
        asyncio.run(write())

    def commit(self):
        self.asked.set()
        self.join(timeout=10)


def _one_more_row(org_id: int) -> None:
    _OtherWriter(_ROWS, {"org_id": org_id, "count": 1, "step": timedelta(seconds=1),
                         "newest": utcnow_naive()}).commit()


def _erasure() -> _OtherWriter:
    return _OtherWriter(text("SELECT pg_advisory_xact_lock(:key)"), {"key": partitions.ERASURE_LOCK_KEY})


@pytest.fixture
async def upgrades(before_swap, monkeypatch):
    """The runs that `python -m treg upgrade` makes of the swap, with a short wait for each lock."""
    await _upgrade_to("0168")
    monkeypatch.setattr(get_settings(), "migration_lock_timeout_s", 1.1)
    monkeypatch.setattr(get_settings(), "migration_lock_retry_pause_s", 0.0)
    real, runs = maintenance.command.upgrade, []

    def upgrade(*args):
        runs.append(1)
        return real(*args)
    monkeypatch.setattr(maintenance.command, "upgrade", upgrade)
    return runs


async def test_the_upgrade_command_does_not_start_the_budget_again_after_a_held_lock(before_swap, upgrades):
    """An attempt holds the table and lets go, for a reader of the sequence. Then a row comes in, and an
    erasure keeps the copy of it waiting until its lock timeout, which the command would answer with
    another run."""
    others, tried = [], []

    def beside(connection, cursor, statement, *args):
        if "IN ACCESS EXCLUSIVE MODE" in statement:
            tried.append(1)
            if len(tried) == 1:
                others.append(_SequenceReader())
        elif "pg_stat_clear_snapshot" in statement and len(others) == 1:
            others[0].end()
            _one_more_row(before_swap)
            others.append(_erasure())
    event.listen(Engine, "before_cursor_execute", beside)
    try:
        with pytest.raises(RuntimeError, match="had held its lock for 0.. s in all, then waited too long"):
            await maintenance.upgrade()
    finally:
        event.remove(Engine, "before_cursor_execute", beside)
        for other in others[1:]:
            other.commit()
    assert (len(upgrades), len(tried)) == (1, 1)
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    await maintenance.upgrade()
    assert await _scalar("SELECT count(*) FROM callrecord") == 41


async def test_the_upgrade_command_tries_again_when_no_lock_was_held_yet(before_swap, upgrades):
    """An erasure keeps the first copy of all waiting until its lock timeout, and ends before the next run."""
    erasures = []

    def beside(connection, cursor, statement, *args):
        if "SELECT pg_advisory_lock" in statement and not erasures:
            erasures.append(_erasure())
        elif "pg_sequence" in statement and erasures:
            erasures[0].commit()
    event.listen(Engine, "before_cursor_execute", beside)
    try:
        await maintenance.upgrade()
    finally:
        event.remove(Engine, "before_cursor_execute", beside)
    assert (len(upgrades), len(erasures)) == (2, 1)
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def test_a_row_that_commits_after_the_copy_passed_its_id_is_copied_under_the_lock(before_swap,
                                                                                        monkeypatch):
    """The last copy before the lock does not wait for older transactions, so it can pass the id of a
    row that is still being written."""
    monkeypatch.setattr(swap, "_QUIET_STATEMENT_S", 60.0)
    one = {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1), "newest": utcnow_naive()}
    real_analyze, real_try, late, tried = swap._analyze, swap._swap_under_lock, [], []

    def a_writer_gets_its_id(bind):
        real_analyze(bind)
        late.append(_OtherWriter(_ROWS, one))          # id 41
        bind.execute(_ROWS, {**one, "count": 5})       # ids 42 to 46

    def it_commits(bind, columns, reached, copied, *args):
        assert (reached, copied) == (40, 46)
        late[0].commit()
        tried.append(real_try(bind, columns, reached, copied, *args))
        return tried[-1]
    monkeypatch.setattr(swap, "_analyze", a_writer_gets_its_id)
    monkeypatch.setattr(swap, "_swap_under_lock", it_commits)
    await _swap_in_process()
    assert tried == [None]
    assert await _scalar("SELECT count(*) FROM callrecord WHERE id = 41") == 1
    assert await _scalar("SELECT count(*) FROM callrecord") == 46


@pytest.mark.parametrize("backfill_between", [False, True])
@pytest.mark.parametrize("copied_before", [False, True], ids=["nothing copied", "copied before"])
async def test_a_row_that_commits_after_a_stopped_upgrade_is_not_lost(before_swap, monkeypatch, copied_before,
                                                                      backfill_between):
    """The upgrade copied past the id of an open writer and stopped before its lock. The highest copied id
    is then no proof that everything below it is copied: the next run, or a backfill, must go back."""
    if copied_before:
        await _upgrade_to("0168")
        assert (await partitions.backfill(35, pause=0))["copied"] == 40
    else:
        async with db.session_maker() as session:
            await session.execute(text("DELETE FROM callrecord"))
            await session.commit()
    monkeypatch.setattr(swap, "_QUIET_STATEMENT_S", 60.0)
    rows = {"org_id": before_swap, "count": 1, "step": timedelta(microseconds=1), "newest": utcnow_naive()}
    real_analyze, late = swap._analyze, []

    def a_writer_gets_its_id(bind):
        real_analyze(bind)
        late.append(_OtherWriter(_ROWS, rows))             # id 41
        bind.execute(_ROWS, {**rows, "count": 20_002})

    def stopped(*args):
        raise RuntimeError("stopped here")
    with monkeypatch.context() as first_run:
        first_run.setattr(swap, "_analyze", a_writer_gets_its_id)
        first_run.setattr(swap, "_swap_under_lock", stopped)
        with pytest.raises(RuntimeError, match="stopped here"):
            await _swap_in_process()
    assert await _scalar("SELECT max(id) FROM callrecord_partitioned") == 20_043
    late[0].commit()
    if backfill_between:
        assert (await partitions.backfill(35, pause=0))["done"]
        assert await _scalar("SELECT count(*) FROM callrecord_partitioned WHERE id = 41") == 1
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord WHERE id = 41") == 1
    assert await _scalar("SELECT count(*) FROM callrecord") == 20_003 + 40 * copied_before


async def test_a_row_that_commits_after_a_lock_was_refused_is_copied_by_the_next_attempt(before_swap, monkeypatch):
    monkeypatch.setattr(swap, "_QUIET_STATEMENT_S", 60.0)
    one = {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1), "newest": utcnow_naive()}
    real_analyze, real_try, late, taken = swap._analyze, swap._swap_under_lock, [], []

    def a_writer_gets_its_id(bind):
        real_analyze(bind)
        late.append(_OtherWriter(_ROWS, one))          # id 41
        bind.execute(_ROWS, {**one, "count": 5})

    def attempt(*args):
        taken.append(real_try(*args))                  # the open insert holds the table: refused
        late[0].commit()
        return taken[-1]
    monkeypatch.setattr(swap, "_analyze", a_writer_gets_its_id)
    monkeypatch.setattr(swap, "_swap_under_lock", attempt)
    await _swap_in_process()
    assert taken == ["lock timeout", None]
    assert await _scalar("SELECT count(*) FROM callrecord WHERE id = 41") == 1
    assert await _scalar("SELECT count(*) FROM callrecord") == 46


async def test_a_session_that_hides_its_activity_counts_as_an_open_writer(before_swap, monkeypatch):
    """With `track_activities` off its transaction shows no start."""
    await _upgrade_to("0168")
    monkeypatch.setattr(swap, "_QUIET_WAIT_S", 0.5)
    writer = await asyncio.to_thread(_OtherWriter, _ROWS, {
        "org_id": before_swap, "count": 1, "step": timedelta(seconds=1), "newest": utcnow_naive()},
        track_activities="off")
    with pytest.raises(RuntimeError, match="track_activities"):
        await _swap_in_process()
    monkeypatch.setattr(partitions, "WRITERS_WAIT_SECONDS", 0.1)
    assert (await partitions.backfill(35, pause=0))["waiting"] == 1
    writer.commit()
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 41


async def test_steady_traffic_beside_long_transactions_does_not_keep_the_swap_from_happening(
        before_swap, monkeypatch):
    """Some transaction elsewhere is always a second old, and more rows come in within a second than
    the swap may copy under its lock."""
    monkeypatch.setattr(swap, "_MAX_TAIL_IDS", 100)
    monkeypatch.setattr(swap, "_LAST_PASS_IDS", 100)
    monkeypatch.setattr(swap, "_QUIET_WAIT_S", 12.0)
    stop = threading.Event()

    def in_thread(work):
        async def run():
            engine = create_async_engine(db._engine.url)
            while not stop.is_set():
                async with engine.begin() as connection:
                    await work(connection)
            await engine.dispose()
        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        thread.start()
        return thread

    async def elsewhere(connection):
        await connection.execute(text("SELECT pg_sleep(1.2)"))

    written = []

    async def calls(connection):
        await connection.execute(_ROWS, {"org_id": before_swap, "count": 20, "newest": utcnow_naive(),
                                         "step": timedelta(milliseconds=1)})
        written.append(20)
        await asyncio.sleep(0.05)
    await _upgrade_to("0168")
    threads = [in_thread(elsewhere)]
    await asyncio.sleep(0.6)
    threads += [in_thread(elsewhere), in_thread(calls)]
    try:
        await _swap_in_process()
    finally:
        stop.set()
        for thread in threads:
            await asyncio.to_thread(thread.join, 20)
    assert sum(written) > 400
    assert await _scalar("SELECT count(*) FROM callrecord") == 40 + sum(written)


@pytest.mark.parametrize("table", ["callrecord", "a week of the new table"])
async def test_waiting_for_an_autovacuum_to_be_cancelled_holds_no_insert_up(before_swap, monkeypatch, table):
    """PostgreSQL cancels an autovacuum only for a request that waits longer than `deadlock_timeout`,
    far longer than inserts may queue. The first lock waits that long, and nothing waits for it.
    Another session stands for the autovacuum: it holds the same lock."""
    monkeypatch.setattr(swap, "_QUIET_STATEMENT_S", 60.0)
    if table != "callrecord":
        table = partitions._name(partitions._week(utcnow_naive().date()))
    real_end, tried, slowest = swap._end_autovacuum, [], []

    def behind_a_vacuum(bind):
        vacuum = _OtherWriter(text(f"LOCK TABLE {table} IN SHARE UPDATE EXCLUSIVE MODE"))
        threading.Timer(1.5, vacuum.commit).start()

        def insert_meanwhile():
            time.sleep(0.5)            # the swap is waiting now
            began = time.monotonic()
            _OtherWriter(_ROWS, {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1),
                                 "newest": utcnow_naive()}).commit()
            slowest.append(time.monotonic() - began)
        writer = threading.Thread(target=insert_meanwhile)
        writer.start()
        tried.append(1)
        real_end(bind)
        writer.join()
    monkeypatch.setattr(swap, "_end_autovacuum", behind_a_vacuum)
    await _swap_in_process()
    assert tried == [1] and slowest[0] < 0.9
    assert await _scalar("SELECT count(*) FROM callrecord") == 41


@pytest.mark.parametrize("step", ["_copy_batch", "_analyze", "_wait_until_quiet", "_late_values",
                                  "_end_autovacuum", "under the lock"])
async def test_an_upgrade_stopped_at_any_step_changes_nothing_and_can_run_again(before_swap, monkeypatch,
                                                                                step):
    """Stopped right after `step` ran once, then calls are written, then the upgrade runs again."""
    monkeypatch.setattr(swap, "_BATCH_ROWS", 15)
    with monkeypatch.context() as stopped:
        if step == "under the lock":            # after its last statement there
            real_names = swap._trade_names
            stopped.setattr(swap, "_trade_names", lambda *args: [*real_names(*args), "RAISE EXCEPTION 'stopped here'"])
        else:
            real = getattr(swap, step)

            def then_stop(*args):
                real(*args)
                raise RuntimeError("stopped here")
            stopped.setattr(swap, step, then_stop)
        with pytest.raises((RuntimeError, DBAPIError), match="stopped here"):
            await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    async with db.session_maker() as session:
        await (await session.connection()).run_sync(_task_ends, before_swap, "ref-30")
        await session.execute(_ROWS, {"org_id": before_swap, "count": 5, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()
    assert await _scalar("SELECT count(*) FROM callrecord") == 45

    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"
    assert await _scalar("SELECT count(*) FROM callrecord") == 45
    assert await _scalar("SELECT max(id) FROM callrecord") == 45
    assert await _late("ref-30") == (True, "valid", 77)


async def test_the_backfill_refuses_after_the_swap(before_swap):
    await _upgrade_to("head")
    out = await partitions.backfill(90, pause=0)
    assert (out["done"], out["copied"]) == (False, 0) and "before the swap" in out["refused"]


async def test_the_backfill_says_what_its_role_lacks_for_the_swap(before_swap):
    await _upgrade_to("0168")
    role = f"callrecord_copier_{os.getpid()}"
    async with db.session_maker() as session:
        assert await partitions._swap_lacks(session) is None
        await session.execute(text(f"DROP ROLE IF EXISTS {role}"))
        await session.execute(text(f"CREATE ROLE {role}"))
        await session.commit()
        try:
            await session.execute(text(f"SET LOCAL ROLE {role}"))
            assert "does not own callrecord, callrecord_id_seq, callrecord_partitioned" \
                in await partitions._swap_lacks(session)
            await session.execute(text(f"ALTER TABLE callrecord_partitioned OWNER TO {role}"))
            await session.commit()
            assert "one owner" in await partitions._swap_lacks(session)
        finally:
            await session.rollback()
            await session.execute(text(f"REASSIGN OWNED BY {role} TO CURRENT_USER"))
            await session.execute(text(f"DROP ROLE {role}"))
            await session.commit()


async def test_an_erasure_after_the_swap_reaches_the_legacy_table(before_swap):
    async with db.session_maker() as session:
        await session.execute(text(str(_STORED).replace("'ref-39', 'ref-40'", "'ref-1'")))
        await session.commit()
    await _upgrade_to("head")
    assert await _erase(before_swap, "ref-1") == (1, 1, 1)
    assert await _parts("callrecord", "ref-1") == _GONE
    assert await _parts("callrecord_legacy", "ref-1") == _GONE


async def test_the_upkeep_analyzes_the_partitioned_table_when_its_estimate_falls_behind(before_swap):
    await _upgrade_to("head")
    async with db.session_maker() as session:
        await session.execute(_ROWS, {"org_id": before_swap, "count": 100, "step": timedelta(seconds=1),
                                      "newest": utcnow_naive()})
        await session.commit()
        for name in (await session.execute(text(
                "SELECT inhrelid::regclass::text FROM pg_inherits "
                "WHERE inhparent = 'callrecord'::regclass"))).scalars().all():
            await session.execute(text(f"ANALYZE {name}"))
        await session.commit()
    assert (await partitions.maintain())["analyzed"] is True
    assert (await partitions.maintain())["analyzed"] is False


async def test_the_upkeep_leaves_the_staged_table_to_the_swap(before_swap):
    """Before the swap the staged table is analyzed by 0169 itself; the cron analyzes only the
    live `callrecord` once it is partitioned."""
    await _upgrade_to("0168")
    await partitions.backfill(35, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        for name in (await session.execute(text(
                "SELECT inhrelid::regclass::text FROM pg_inherits "
                "WHERE inhparent = 'callrecord_partitioned'::regclass"))).scalars().all():
            await session.execute(text(f"ANALYZE {name}"))
        await session.commit()
    assert await partitions.analyze_if_stale() is False


async def test_the_admin_total_sums_the_partitions_and_counts_no_copied_call_twice(before_swap):
    from treg.routers.admin import admin_stats

    await _upgrade_to("head")
    async with db.session_maker() as session:
        await session.execute(text("ANALYZE callrecord"))
        await session.execute(text("ANALYZE callrecord_legacy"))
        await session.commit()
    async with db.session_maker() as session:
        stats = await admin_stats("admin", session)
    assert stats["totals"]["calls"] == 40


async def test_a_call_past_the_32_bit_range_is_found_by_its_numeric_id():
    """`GET /calls/{id}/result` reads an all-digit id as the row id; a 64-bit one must still be.
    Runs on SQLite too."""
    from types import SimpleNamespace

    from treg.application import call_history

    await db.reset_db()
    caller = SimpleNamespace(org_id=7, membership=SimpleNamespace(pinned_tags=None),
                             org=SimpleNamespace(created_at=datetime(2026, 1, 1)))
    async with db.session_maker() as session:
        session.add(CallRecord(id=INT4_MAX + 1, org_id=7, user_email="a@example.test",
                               tool_name="echo", method="GET", path="/", status_code=200))
        await session.commit()
        assert (await call_history.result(session, caller, str(INT4_MAX + 1)))["id"] == INT4_MAX + 1
        with pytest.raises(call_history.CallNotFound):
            await call_history.result(session, caller, "9" * 20)


@pytest.fixture
async def three_days_copied(before_swap, monkeypatch):
    """40 calls, one at each UTC midnight, of which the copy holds the newest, of the last three days."""
    monkeypatch.setattr(swap, "_INLINE_IDS", 10)
    await _upgrade_to("0168")
    async with db.session_maker() as session:
        await session.execute(text(
            "UPDATE callrecord SET created_at = CAST(:today AS timestamp) - (40 - id) * interval '1 day'"),
            {"today": old_calls.day_start_utc()})
        await session.commit()
    await _run(*_HISTORIES)
    await partitions.backfill(3, batch_rows=1, pause=0)
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 3


def _old_calls_after(monkeypatch, days: int) -> None:
    monkeypatch.setattr(get_settings(), "old_calls_url", "http://clickhouse.example.test")
    monkeypatch.setattr(get_settings(), "old_calls_after_days", days)


async def test_days_that_old_calls_leave_to_this_database_must_be_copied(three_days_copied, monkeypatch):
    """And a whole day more than those: ids and times do not rise in the same order at the line."""
    _old_calls_after(monkeypatch, 5)
    with pytest.raises(RuntimeError, match="N of at least 7"):
        await _swap_in_process()
    await partitions.backfill(6, batch_rows=1, pause=0)
    with pytest.raises(RuntimeError, match="N of at least 7"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    await partitions.backfill(7, batch_rows=1, pause=0)
    await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p"
    assert await _scalar("SELECT count(*) FROM callrecord") == 7


async def test_two_whole_days_are_copied_with_the_shortest_line_and_no_call_is_on_neither_side(
        three_days_copied, monkeypatch):
    """The line moves a day at every UTC midnight: what it leaves to this database must be there at the
    swap and still after the next midnight."""
    _old_calls_after(monkeypatch, 1)
    async with db.session_maker() as session:
        await session.execute(text("DELETE FROM callrecord_partitioned WHERE id = 38"))
        await session.commit()
    with pytest.raises(RuntimeError, match="N of at least 3"):   # two whole days and today
        await _swap_in_process()
    await partitions.backfill(3, batch_rows=1, pause=0)
    await _swap_in_process()
    left_out = await _scalar("SELECT max(created_at) FROM callrecord_legacy o "
                             "WHERE NOT EXISTS (SELECT 1 FROM callrecord n WHERE n.id = o.id)")
    today = old_calls.day_start_utc()
    for midnight in (today, today + timedelta(days=1)):
        monkeypatch.setattr(old_calls, "day_start_utc", lambda midnight=midnight: midnight)
        assert left_out < old_calls.line() - timedelta(days=1)
    async with db.session_maker() as session:      # and no recount or repair takes a day before for whole
        assert await partitions.whole_from(session) == today - timedelta(days=2)


async def test_the_line_can_move_back_a_day_at_once_and_a_day_more_at_each_midnight(three_days_copied, monkeypatch):
    """The swap needs two whole days with a line of one day. The new table is whole from exactly the line of
    two days, so that can be set the same day, and no midnight passes with a line of one. A longer one than
    the table is whole for would show calls on neither side."""
    _old_calls_after(monkeypatch, 1)
    await _swap_in_process()
    async with db.session_maker() as session:
        whole = await partitions.whole_from(session)
        lost = ("SELECT count(*) FROM callrecord_legacy o WHERE o.created_at >= :line "
                "AND NOT EXISTS (SELECT 1 FROM callrecord n WHERE n.id = o.id AND n.created_at = o.created_at)")
        today = old_calls.day_start_utc()
        for later in range(4):
            monkeypatch.setattr(old_calls, "day_start_utc", lambda later=later: today + timedelta(days=later))
            _old_calls_after(monkeypatch, 2 + later)
            assert old_calls.line() == whole
            assert await _scalar(lost, line=old_calls.line()) == 0
            _old_calls_after(monkeypatch, 3 + later)
            assert await _scalar(lost, line=old_calls.line()) == 1


async def test_without_old_calls_every_call_must_be_copied(three_days_copied):
    """Nothing would show the others after the swap, and nothing could copy them any more."""
    with pytest.raises(RuntimeError, match="N of at least 4[01]"):
        await _swap_in_process()
    assert await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "r"
    await partitions.backfill(41, pause=0)
    await _swap_in_process()
    assert await _scalar("SELECT count(*) FROM callrecord") == 40
