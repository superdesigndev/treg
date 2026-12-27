"""The partitioned call record table is prepared beside the live one (alembic 0164 and 0165).

The PostgreSQL cases run against a real server (`TREG_TEST_DB_URL`, the Postgres CI job): the
backfill copies history newest first into `callrecord_partitioned`, resumes, notes when it first
ran, and paces itself; team deletion clears the team's copied rows. Readers still read the plain
`callrecord`. On SQLite every step is a no-op.
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from treg import audit, worker
from treg.application import call_record_partitions as partitions
from treg.application import evidence_retention, key_spend_rollup
from treg.config import get_settings
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import db
from treg.models import ApiKeySpendDay, CallRecord, EndpointRefusalHour, LedgerEntry, Membership, Org, User
from treg.timeutil import utcnow_naive
from tests.test_alembic_baseline import _drop_everything, _upgrade_to


real_backfill = partitions.backfill

_ROWS = text("""
    INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind, client,
                            call_ref, budget_dim, budget_val, created_at, cached)
    SELECT :org_id, 'member@example.test', 'echo', 'GET', '/', 200, 'call', '', 'ref-' || n, '', '',
           CAST(:newest AS timestamp) - (:count - n) * CAST(:step AS interval), false
    FROM generate_series(1, :count) AS n
""")


async def _scalar(sql: str, **params):
    async with db.session_maker() as session:
        return (await session.execute(text(sql), params)).scalar()


async def add_later_team_tables(session) -> None:
    """The team tables newer than this schema, which today's team deletion also clears."""
    await (await session.connection()).run_sync(EndpointRefusalHour.__table__.create)


@pytest.fixture
async def before_swap(monkeypatch):
    """A database at 0168 (before the swap) with one team and 40 calls, one per hour, the newest a minute old."""
    if db._engine.dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("0168")   # team deletion and erasure write `callrecordremoval`
        async with db.session_maker() as session:
            await add_later_team_tables(session)
            session.add(org := Org(name="swap", slug="swap"))
            await session.flush()
            org_id = org.id
            await session.execute(_ROWS, {"org_id": org_id, "count": 40, "step": timedelta(hours=1),
                                          "newest": utcnow_naive() - timedelta(minutes=1)})
            await session.commit()
        yield org_id
    finally:
        await audit.drain()
        await _drop_everything()
        await db.reset_db()


async def test_the_copy_runs_newest_first_and_a_stopped_run_resumes(before_swap):
    first = await partitions.backfill(1, batch_rows=4, max_seconds=0, pause=0)
    assert (first["phase"], first["copied"], first["done"]) == ("before_swap", 4, False)
    assert await _scalar("SELECT min(id) FROM callrecord_partitioned") == 37

    # Rows are an hour apart, so one day of history is the newest 24: ids 17 to 40.
    rest = await partitions.backfill(1, batch_rows=4, pause=0)
    assert rest["done"] is True
    assert await _scalar("SELECT min(id) FROM callrecord_partitioned") == 17
    assert (await partitions.backfill(1, batch_rows=4, pause=0))["copied"] == 0
    # The live table is untouched: readers still read every row from it.
    assert await _scalar("SELECT count(*) FROM callrecord") == 40


async def test_the_first_batch_leaves_out_rows_written_while_it_waits(before_swap, monkeypatch):
    """The batch chose its rows, then waited for its locks: rows committed meanwhile would come on
    top of `batch_rows`, however many they are."""
    real_locks = partitions.lock_copy_batch

    async def rows_arrive_first(batch) -> bool:
        async with db.session_maker() as session:
            await session.execute(_ROWS, {"org_id": before_swap, "count": 30,
                                          "step": timedelta(milliseconds=1), "newest": utcnow_naive()})
            await session.commit()
        return await real_locks(batch)
    monkeypatch.setattr(partitions, "lock_copy_batch", rows_arrive_first)
    assert (await partitions.backfill(1, batch_rows=4, max_seconds=0, pause=0))["copied"] == 4
    assert await _scalar("SELECT max(id) FROM callrecord_partitioned") == 40
    monkeypatch.setattr(partitions, "lock_copy_batch", real_locks)
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["copied"] == 66


@pytest.mark.parametrize("copied_before", [False, True], ids=["first run", "catch-up"])
async def test_a_row_that_commits_late_is_never_left_out(before_swap, monkeypatch, copied_before):
    """A writer got its id, then waits; more ids than the overlap commit above it. A copy past that
    id would never look for it again, so the run waits for the writer and, past its limit, copies
    nothing and is not done."""
    monkeypatch.setattr(partitions, "WRITERS_WAIT_SECONDS", 0.2, raising=False)
    if copied_before:
        assert (await partitions.backfill(31, batch_rows=10, pause=0))["done"] is True
    before = await _scalar("SELECT count(*) FROM callrecord_partitioned")
    one = {"org_id": before_swap, "count": 1, "step": timedelta(seconds=1), "newest": utcnow_naive()}
    async with db.session_maker() as late:
        await late.execute(_ROWS, one)
        async with db.session_maker() as session:
            await session.execute(_ROWS, {**one, "count": 30})
            await session.commit()
        stopped = await partitions.backfill(31, batch_rows=10, pause=0)
        assert stopped["done"] is False and stopped["waiting"] == 1 and stopped["copied"] == 0
        assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == before

        monkeypatch.setattr(partitions, "WRITERS_WAIT_SECONDS", 30)
        run = asyncio.create_task(partitions.backfill(31, batch_rows=10, pause=0))
        await asyncio.sleep(0.5)
        assert not run.done()
        await late.commit()
    assert (await run)["done"] is True
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 71
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned WHERE id = 41") == 1


async def test_a_sequence_that_caches_ids_is_refused(before_swap):
    async with db.session_maker() as session:
        await session.execute(text("ALTER SEQUENCE callrecord_id_seq CACHE 20"))
        await session.commit()
    out = await partitions.backfill(31, batch_rows=10, pause=0)
    assert out["done"] is False and "CACHE 20" in out["refused"]
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0


@pytest.fixture
def no_older_writer(monkeypatch):
    """The transaction under test began after the run's wait for older ones, so only the locks
    stand between it and the copy."""
    async def none_open(*args, **options) -> int:
        return 0
    monkeypatch.setattr(partitions, "open_writers", none_open)


async def test_the_backfill_notes_when_its_first_run_started(before_swap):
    """The swap resyncs late verdicts from the moment the copy began; later runs keep it."""
    started = utcnow_naive()
    await partitions.backfill(1, batch_rows=10, pause=0)
    note = json.loads(await _scalar("SELECT obj_description('callrecord_partitioned'::regclass, 'pg_class')"))
    first = note[partitions.NOTE_BACKFILL_STARTED]
    assert started - timedelta(seconds=5) <= datetime.fromisoformat(first) <= utcnow_naive()
    await partitions.backfill(2, batch_rows=10, pause=0)
    again = json.loads(await _scalar("SELECT obj_description('callrecord_partitioned'::regclass, 'pg_class')"))
    assert again[partitions.NOTE_BACKFILL_STARTED] == first


async def test_team_deletion_clears_the_team_rows_the_backfill_copied(before_swap):
    """The staged table has no foreign key to `org`, so deletion removes the copies itself."""
    await partitions.backfill(31, batch_rows=10, pause=0)
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 40
    async with db.session_maker() as session:
        org = await session.get(Org, before_swap)
        await cascade_delete_org(org, session)
        await session.commit()
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0
    assert await _scalar("SELECT count(*) FROM callrecord") == 0


async def _delete_team(session, org_id: int) -> None:
    await cascade_delete_org(await session.get(Org, org_id), session)


async def test_a_copy_batch_lets_an_open_team_deletion_finish_first(before_swap, no_older_writer):
    """A batch that read the live rows before an open deletion committed would copy a team that is
    going, after the deletion's last pass. It retries instead, and meanwhile leaves the erasure
    lock free, which a deletion of several teams may be waiting behind."""
    async with db.session_maker() as session:
        await _delete_team(session, before_swap)
        copy = asyncio.create_task(partitions.backfill(31, batch_rows=10, pause=0))
        await asyncio.sleep(0.5)
        assert not copy.done()
        async with db.session_maker() as erasure:
            await asyncio.wait_for(partitions.wait_for_copy_batches(erasure), timeout=5)
        await session.commit()
    assert (await copy)["done"] is True
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0


async def test_a_team_deletion_takes_what_the_copy_batch_in_flight_commits(before_swap):
    """The other order: the deletion starts while a batch holds its rows uncommitted, waits for the
    batch, and removes what it copied. No further backfill run is needed."""
    async def delete_team() -> None:
        async with db.session_maker() as session:
            await _delete_team(session, before_swap)
            await session.commit()

    today = utcnow_naive().date()
    await partitions.ensure([today, today - timedelta(days=7)], parent=partitions.STAGED)
    async with db.session_maker() as batch:
        assert await partitions.lock_copy_batch(batch)
        await batch.execute(text("INSERT INTO callrecord_partitioned SELECT * FROM callrecord"))
        deletion = asyncio.create_task(delete_team())
        await asyncio.sleep(0.5)
        assert not deletion.done()
        await batch.commit()
    await deletion
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0
    assert await _scalar("SELECT count(*) FROM callrecord") == 0


async def _expire(ref: str) -> None:
    """Give a call old failure evidence, just past its retention, and its week a partition."""
    at = evidence_retention.cutoff() - timedelta(minutes=1)
    async with db.session_maker() as session:
        await session.execute(text("UPDATE callrecord SET created_at = :at, error_request = 'request', "
                                   "error_response = 'aged data' WHERE call_ref = :ref"),
                              {"at": at, "ref": ref})
        await session.commit()
    await partitions.ensure([at.date()], parent=partitions.STAGED)


async def _evidence(table: str, ref: str) -> tuple:
    async with db.session_maker() as session:
        return tuple((await session.execute(text(
            f"SELECT error_request, error_response FROM {table} WHERE call_ref = :ref"), {"ref": ref})).one())


_EXPIRED = (evidence_retention.ERROR_EVIDENCE_EXPIRED,) * 2


async def test_the_evidence_purge_blanks_the_copies(before_swap):
    await _expire("ref-1")
    await partitions.backfill(31, batch_rows=10, pause=0)
    assert await _evidence("callrecord_partitioned", "ref-1") == ("request", "aged data")
    out = await evidence_retention.purge()
    assert (out["purged"], out["error"]) == (1, None)
    assert await _evidence("callrecord", "ref-1") == _EXPIRED
    assert await _evidence("callrecord_partitioned", "ref-1") == _EXPIRED


async def test_the_evidence_purge_blanks_the_replaced_table(before_swap):
    await _expire("ref-1")
    await partitions.backfill(31, batch_rows=10, pause=0)
    await _trade_names()
    assert (await evidence_retention.purge())["error"] is None
    assert await _evidence("callrecord_legacy", "ref-1") == _EXPIRED
    assert await _evidence("callrecord", "ref-1") == _EXPIRED


async def test_the_evidence_purge_reaches_a_row_the_batch_in_flight_read_before_it(before_swap):
    """The batch read the row before it was blanked and commits after the live table is done: the
    purge waits for it before it blanks the copy, so no unblanked copy is left."""
    await _expire("ref-1")
    async with db.session_maker() as batch:
        assert await partitions.lock_copy_batch(batch)
        await batch.execute(text("INSERT INTO callrecord_partitioned SELECT * FROM callrecord "
                                 "WHERE call_ref = 'ref-1'"))
        purge = asyncio.create_task(evidence_retention.purge())
        for _ in range(50):
            if await _evidence("callrecord", "ref-1") == _EXPIRED:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        assert not purge.done()
        await batch.commit()
    assert (await purge)["error"] is None
    assert await _evidence("callrecord_partitioned", "ref-1") == _EXPIRED


async def _trade_names() -> None:
    """The two tables as the swap leaves them: the partitioned one is `callrecord`."""
    async with db.session_maker() as session:
        await session.execute(text("ALTER TABLE callrecord RENAME TO callrecord_legacy"))
        await session.execute(text("ALTER TABLE callrecord_partitioned RENAME TO callrecord"))
        await session.commit()
    await db._engine.dispose()   # as after a deploy: no prepared statement outlives the swap


async def test_team_deletion_clears_the_replaced_table_too(before_swap):
    """A process of this build can still run just after the partitioned table took the name."""
    await partitions.backfill(31, batch_rows=10, pause=0)
    await _trade_names()
    async with db.session_maker() as session:
        await cascade_delete_org(await session.get(Org, before_swap), session)
        await session.commit()
    assert await _scalar("SELECT count(*) FROM callrecord") == 0
    assert await _scalar("SELECT count(*) FROM callrecord_legacy") == 0


_STORED = text("UPDATE callrecord SET path = 'https://api.example.test/people?name=someone', "
               "params_hash = 'p', error_request = 'GET /people?name=someone', "
               "archive_key_hash = 'k', archive_content_hash = 'c', served_content_hash = 's' "
               "WHERE call_ref IN ('ref-39', 'ref-40')")
_ERASED_PARTS = ("SELECT path, params_hash, error_request, error_response, archive_key_hash, "
                 "archive_content_hash, served_content_hash FROM {table} WHERE call_ref = :ref")


async def _parts(table: str, ref: str):
    async with db.session_maker() as session:
        return tuple((await session.execute(text(_ERASED_PARTS.format(table=table)), {"ref": ref})).one())


_GONE = ("https://api.example.test", None, evidence_retention.ERROR_EVIDENCE_ERASED, None, None, None, None)


async def test_an_erasure_of_call_data_reaches_the_copied_rows(before_swap):
    """The copy becomes the table readers read: a row erased after it was copied must be erased
    in the copy too, and only the named rows change."""
    async with db.session_maker() as session:
        await session.execute(_STORED)
        await session.commit()
    await partitions.backfill(31, batch_rows=10, pause=0)
    kept = await _parts("callrecord_partitioned", "ref-39")
    async with db.session_maker() as session:
        counts = await evidence_retention.erase_for_calls(
            session, before_swap, evidence=["ref-40"], unlink=["ref-40"], trim=["ref-40"])
        await session.commit()
    assert counts == (1, 1, 1)
    assert await _parts("callrecord", "ref-40") == _GONE
    assert await _parts("callrecord_partitioned", "ref-40") == _GONE
    assert await _parts("callrecord_partitioned", "ref-39") == kept == await _parts("callrecord", "ref-39")
    # A later run copies nothing back over it.
    await partitions.backfill(31, batch_rows=10, pause=0)
    assert await _parts("callrecord_partitioned", "ref-40") == _GONE


async def test_an_erasure_of_call_data_reaches_the_replaced_table(before_swap):
    async with db.session_maker() as session:
        await session.execute(_STORED)
        await session.commit()
    await partitions.backfill(31, batch_rows=10, pause=0)
    await _trade_names()
    async with db.session_maker() as session:
        assert await evidence_retention.erase_for_calls(
            session, before_swap, evidence=["ref-40"], unlink=["ref-40"], trim=["ref-40"]) == (1, 1, 1)
        await session.commit()
    assert await _parts("callrecord", "ref-40") == _GONE
    assert await _parts("callrecord_legacy", "ref-40") == _GONE


async def test_a_copy_batch_waits_for_an_erasure_in_progress(before_swap, no_older_writer):
    """A batch that read the live rows before an open erasure committed would copy what the
    erasure is removing. It waits for the erasure, then copies the erased rows."""
    async with db.session_maker() as session:
        await session.execute(_STORED)
        await session.commit()
    async with db.session_maker() as session:
        await evidence_retention.erase_for_calls(
            session, before_swap, evidence=["ref-40"], unlink=["ref-40"], trim=["ref-40"])
        copy = asyncio.create_task(partitions.backfill(31, batch_rows=10, pause=0))
        await asyncio.sleep(0.5)
        assert not copy.done()
        assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0
        await session.commit()
    assert (await copy)["copied"] == 40
    assert await _parts("callrecord_partitioned", "ref-40") == _GONE


async def test_an_erasure_waits_for_the_copy_batch_in_flight(before_swap):
    """The other order: the erasure starts while a batch holds its rows uncommitted, waits for
    the batch, and then finds the copy."""
    async with db.session_maker() as session:
        await session.execute(_STORED)
        await session.commit()

    async def erase() -> None:
        async with db.session_maker() as session:
            await evidence_retention.erase_for_calls(
                session, before_swap, evidence=["ref-40"], unlink=["ref-40"], trim=["ref-40"])
            await session.commit()

    async with db.session_maker() as batch:
        await partitions.ensure([utcnow_naive().date()], parent=partitions.STAGED)
        await partitions.wait_for_copy_batches(batch)
        await batch.execute(text("INSERT INTO callrecord_partitioned SELECT * FROM callrecord "
                                 "WHERE call_ref = 'ref-40'"))
        erasure = asyncio.create_task(erase())
        await asyncio.sleep(0.5)
        assert not erasure.done()
        await batch.commit()
    await erasure
    assert await _parts("callrecord_partitioned", "ref-40") == _GONE


async def _swapped(whole_from: datetime, keep: str) -> None:
    """The swap as the jobs beside it see it: one transaction leaves in `callrecord` the rows `keep` names."""
    async with db.session_maker() as session:
        for statement in (
                "ALTER TABLE callrecord RENAME TO callrecord_legacy",
                "ALTER TABLE callrecord_partitioned RENAME TO callrecord",
                f"INSERT INTO callrecord SELECT * FROM callrecord_legacy WHERE {keep} ON CONFLICT DO NOTHING",
                f"COMMENT ON TABLE callrecord IS '{json.dumps({partitions.NOTE_WHOLE_FROM: whole_from.isoformat()})}'"):
            await session.execute(text(statement))
        await session.commit()


async def test_a_members_last_activity_is_kept_from_the_table_that_was_replaced(before_swap):
    """`callrecord` no longer has it, and the member did nothing since the usage history began."""
    from treg.application import call_usage_rollup
    seen = utcnow_naive() - timedelta(days=90)
    async with db.session_maker() as session:
        session.add(user := User(email="idle@example.test"))
        await session.flush()
        session.add(Membership(user_id=user.id, org_id=before_swap, token_hash="idle", created_at=seen))
        session.add(CallRecord(org_id=before_swap, user_email=user.email, tool_name="t", method="CHECKIN", path="/",
                               status_code=200, kind="checkin", created_at=seen))
        await session.commit()
    await _swapped(utcnow_naive(), "false")
    assert await _scalar("SELECT count(*) FROM callrecord WHERE kind = 'checkin'") == 0
    await call_usage_rollup.refresh(db.session_maker)
    assert (await call_usage_rollup.keep_last_seen(db.session_maker, db.session_maker, on_primary=True))["kept"] == 1
    assert await _scalar("SELECT last_at FROM callusageday WHERE user_email = 'idle@example.test'") == seen


async def test_a_recount_under_way_when_the_table_is_swapped_keeps_the_keys(before_swap, monkeypatch):
    """It chose the last two days before the swap, and looks their calls up after it."""
    today = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0)
    async with db.session_maker() as session:
        await session.execute(text("DELETE FROM callrecord"))
        for age in (1, 2, 3):
            at = today - timedelta(days=age, hours=-9)
            session.add(CallRecord(org_id=before_swap, user_email="a@example.test", tool_name="t", method="GET",
                                   path="/", status_code=200, call_ref=f"c{age}", api_key_id=7, created_at=at))
            session.add(LedgerEntry(id=f"e{age}", org_id=before_swap, kind="settle", amount_micro=-5,
                                    call_id=f"c{age}", endpoint_id="exa.search", created_at=at))
        await session.commit()
    await partitions.ensure([(today - timedelta(days=age)).date() for age in range(4)], parent=partitions.STAGED)

    async def spend():
        async with db.session_maker() as session:
            return {(row.day, row.api_key_id): row.spent_micro
                    for row in (await session.execute(select(ApiKeySpendDay))).scalars()}
    await key_spend_rollup.refresh(db.session_maker, now=today + timedelta(minutes=1))     # folded, not recounted
    right = {(f"{today - timedelta(days=age):%Y-%m-%d}", 7): 5 for age in (1, 2, 3)}
    assert await spend() == right
    real, swapped = key_spend_rollup._recount_team, []

    async def after_the_swap(*args, **kwargs):
        await _swapped(today - timedelta(days=1), "call_ref = 'c1'")
        swapped.append(1)
        return await real(*args, **kwargs)
    monkeypatch.setattr(key_spend_rollup, "_recount_team", after_the_swap)
    await key_spend_rollup.refresh(db.session_maker, now=today + timedelta(hours=1))
    assert swapped and await spend() == right
    monkeypatch.setattr(key_spend_rollup, "_recount_team", real)
    await key_spend_rollup.refresh(db.session_maker, now=today + timedelta(days=1, hours=1))   # the next night
    assert await spend() == right


async def test_retention_is_refused_on_the_partitioned_table(before_swap, monkeypatch):
    monkeypatch.setattr(get_settings(), "callrecord_retention_days", 14)
    assert (await partitions.maintain())["dropped"] == []       # a plain table has nothing to drop
    await _trade_names()
    async with db.session_maker() as session:
        assert await partitions.whole_from(session) is None                    # no call was left out
    with pytest.raises(RuntimeError, match="TREG_CALLRECORD_RETENTION_DAYS must stay 0"):
        await partitions.maintain()
    async with db.session_maker() as session:                                  # the coming weeks are there all the same
        assert len(await partitions._week_tables(session)) == partitions.WEEKS_AHEAD + 1


async def test_without_partitions_every_step_is_a_no_op():
    """SQLite, and a PostgreSQL database built from the models (as the other tests use)."""
    await db.reset_db()
    assert await partitions.maintain() == {"created": [], "dropped": [], "analyzed": False}
    assert await partitions.drop_expired(1) == []
    assert (await partitions.backfill(30))["copied"] == 0
    async with db.session_maker() as session:
        session.add(CallRecord(user_email="a@example.test", tool_name="echo", method="GET",
                               path="/", status_code=200))
        await session.commit()
        assert (await session.execute(select(func.count()).select_from(CallRecord))).scalar_one() == 1


def test_the_backfill_paces_itself_by_default(monkeypatch):
    seen = {}

    async def backfill(days, **options):
        seen.update(options, days=days)
        return {}
    monkeypatch.setattr(partitions, "backfill", backfill)
    assert worker.main(["admin", "callrecord-backfill", "--days", "31"]) == 0
    assert seen == {"days": 31, "batch_rows": 5_000, "max_seconds": None, "pause": 0.5,
                    "max_replica_lag": None}
    assert worker.main(["admin", "callrecord-backfill", "--days", "31", "--pause-seconds", "2"]) == 0
    assert seen["pause"] == 2
    defaults = inspect.signature(real_backfill).parameters
    assert (defaults["batch_rows"].default, defaults["pause"].default) == (5_000, 0.5)


async def test_a_failed_partition_upkeep_fails_the_rollup_run_after_the_fold(monkeypatch, caplog):
    """A missing week refuses every audit row, so an upkeep failure must reach an alert: the
    run logs it as an error and exits 1, and the fold still runs."""
    import treg.infra.db as infra_db
    from treg.application import call_usage_rollup

    async def verified():
        return None

    async def broken():
        raise RuntimeError("canceling statement due to lock timeout")
    folded = []

    async def refresh(**options):
        folded.append(options)
        return {"rows": 0}
    monkeypatch.setattr(infra_db, "verify_db", verified)
    monkeypatch.setattr(partitions, "maintain", broken)
    monkeypatch.setattr(call_usage_rollup, "refresh", refresh)

    with caplog.at_level("ERROR", logger="treg.worker"):
        assert await worker._usage_rollup(argparse.Namespace(max_rows=10)) == 1
    assert folded and "callrecord partition upkeep failed" in caplog.text



@pytest.fixture
async def at_head():
    """The database every later revision builds: a revision that changes `callrecord` alone
    fails the parity tests. Once `callrecord` is the partitioned table there is nothing to keep
    in step, and they skip."""
    if db._engine.dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("head")
        if await _scalar("SELECT relkind::text FROM pg_class WHERE oid = 'callrecord'::regclass") == "p":
            pytest.skip("callrecord is partitioned: nothing left to keep in step")
        yield
    finally:
        await _drop_everything()
        await db.reset_db()


async def test_the_staged_table_has_the_live_tables_columns(at_head):
    """The copy names the live table's columns, so a column added to `callrecord` before the swap
    must be added to `callrecord_partitioned` in the same migration; this fails until it is."""
    shape = text("""
        SELECT attname, format_type(atttypid, atttypmod), attnotnull FROM pg_attribute
        WHERE attrelid = to_regclass(:name) AND attnum > 0 AND NOT attisdropped ORDER BY attnum""")
    async with db.session_maker() as session:
        live = (await session.execute(shape, {"name": "callrecord"})).all()
        staged = (await session.execute(shape, {"name": "callrecord_partitioned"})).all()
    widened = {("id", "integer", True): ("id", "bigint", True)}
    assert [widened.get(tuple(c), tuple(c)) for c in live] == [tuple(c) for c in staged]


async def test_each_run_first_deletes_copies_of_deleted_teams(before_swap):
    """A team whose rows went without the cascade leaves copies; the next run removes them."""
    await partitions.backfill(31, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        await session.execute(text("DELETE FROM callrecord WHERE org_id = :id"), {"id": before_swap})
        await session.execute(text("DELETE FROM org WHERE id = :id"), {"id": before_swap})
        await session.commit()
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 40
    out = await partitions.backfill(31, batch_rows=10, pause=0)
    assert out["deleted_orphans"] == 40
    async with db.session_maker() as session:
        session.add(Org(name="kept", slug="kept"))
        await session.commit()
    assert await partitions.delete_rows_of_deleted_teams(batch=15) == 0
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0


async def test_a_small_team_is_swept_without_reading_every_partition(before_swap):
    """Fresh partitions have no statistics: a delete bounded only by the chosen keys is planned as
    a join with a scan of all of them, once for every deleted team."""
    async with db.session_maker() as session:
        session.add(small := Org(name="small", slug="small"))
        await session.flush()
        await session.execute(_ROWS, {"org_id": before_swap, "count": 20_000, "step": timedelta(minutes=2),
                                      "newest": utcnow_naive()})
        await session.execute(_ROWS, {"org_id": small.id, "count": 20, "step": timedelta(days=1),
                                      "newest": utcnow_naive()})
        await session.commit()
        small_id = small.id
    await partitions.backfill(31, batch_rows=5_000, pause=0)
    statement = str(partitions._delete_team_rows(partitions.STAGED).compile())
    async with db.session_maker() as session:
        plan = "\n".join((await session.execute(text(
            "EXPLAIN " + statement.replace(":org_id", str(small_id)).replace(":batch", "10000")
        ))).scalars().all())
    # A scan of a partition with a handful of rows is fine, if it is bounded by the team.
    lines = [*plan.splitlines(), ""]
    unbounded = [line for line, after in zip(lines, lines[1:], strict=False)
                 if "Seq Scan" in line and "org_id" not in after]
    assert not unbounded, plan


async def test_the_backfill_waits_while_the_replica_lags(before_swap, monkeypatch):
    lags = iter([30.0, 30.0, 0.0])
    asked = []

    async def lag() -> float:
        asked.append(1)
        return next(lags, 0.0)
    async def a_replica() -> bool:
        return True
    monkeypatch.setattr(partitions, "replica_lag_seconds", lag)
    monkeypatch.setattr(partitions, "reads_a_replica", a_replica)
    monkeypatch.setattr(partitions, "REPLICA_LAG_POLL_SECONDS", 0)
    out = await partitions.backfill(31, batch_rows=10, pause=0, max_replica_lag=5)
    assert out["replica_waits"] == 2 and out["done"] is True
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 40
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["replica_waits"] == 0


async def test_a_replica_lag_brake_without_a_replica_is_refused(before_swap):
    """Without a replica the read pool is the primary, whose lag always reads 0: the brake would
    never wait, so the run refuses instead of copying unbraked."""
    assert not await partitions.reads_a_replica()
    out = await partitions.backfill(31, batch_rows=10, pause=0, max_replica_lag=5)
    assert out["done"] is False and "read replica" in out["refused"]
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0


async def test_the_staged_table_has_the_live_tables_indexes(at_head):
    """The swap gives the staged table the live table's name and index names, so every index the
    live table has (a migration adding one before the swap) must exist on the staged table too."""
    defs = text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :name")

    def normalized(rows, table):
        return {d.replace("ON ONLY ", "ON ").replace(f"{table}", "callrecord")
                for name, d in rows if not name.endswith("_pkey")}
    async with db.session_maker() as session:
        live = (await session.execute(defs, {"name": "callrecord"})).all()
        staged = (await session.execute(defs, {"name": "callrecord_partitioned"})).all()
    assert normalized(live, "callrecord") == normalized(staged, "callrecord_partitioned")
    assert len(live) > 10


async def _task_ends(org_id: int, ref: str, at: datetime | None = None) -> None:
    """The async task of a call ends, and its values land on the call's row."""
    async with db.session_maker() as session:
        await session.execute(text(
            "INSERT INTO asynctaskrecord (call_id, org_id, provider, endpoint_id, reserved_micro, descriptor, "
            "settlement_basis, created_at, next_check_at, attempts, consecutive_failures, status, error, "
            "completed_at) VALUES (:ref, :org_id, 'p', 'e', 0, '{}', '{}', :at, :at, 0, 0, 'settled', '', :at)"),
            {"ref": ref, "org_id": org_id, "at": at or utcnow_naive()})
        await session.execute(text("UPDATE callrecord SET hit = true, verdict = 'valid', "
                                   "cost_charged_micro = 1234 WHERE call_ref = :ref"), {"ref": ref})
        await session.commit()


async def _late(ref: str):
    async with db.session_maker() as session:
        return tuple((await session.execute(text(
            "SELECT hit, verdict, cost_charged_micro FROM callrecord_partitioned WHERE call_ref = :ref"),
            {"ref": ref})).one())


async def test_each_run_takes_the_late_values_of_calls_of_any_age(before_swap):
    """The task of a call made 39 hours ago ends only now: it waited for a worker."""
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["resynced"] == 0
    await _task_ends(before_swap, "ref-1")
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["resynced"] == 1
    assert await _late("ref-1") == (True, "valid", 1234)
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["resynced"] == 0


async def test_late_values_stopped_half_way_go_on_from_the_note(before_swap):
    await partitions.backfill(31, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        note = await partitions.staged_note(session)
        note.update({partitions.NOTE_BACKFILL_STARTED: (utcnow_naive() - timedelta(hours=6)).isoformat()})
        del note[partitions.NOTE_LATE_VALUES_UPTO]
        await partitions._write_note(session, note)
    await _task_ends(before_swap, "ref-1", utcnow_naive() - timedelta(hours=5))
    await _task_ends(before_swap, "ref-2", utcnow_naive() - timedelta(hours=1))
    first = await partitions.backfill(31, batch_rows=10, pause=0, max_seconds=0)
    assert (first["done"], first["resynced"]) == (False, 1)
    assert (await _late("ref-1"), await _late("ref-2")) == ((True, "valid", 1234), (None, None, None))
    second = await partitions.backfill(31, batch_rows=10, pause=0)
    assert (second["done"], second["resynced"]) == (True, 1)


async def test_the_orphan_sweep_paces_between_delete_batches(before_swap):
    await partitions.backfill(31, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        await session.execute(text("DELETE FROM callrecord WHERE org_id = :id"), {"id": before_swap})
        await session.execute(text("DELETE FROM org WHERE id = :id"), {"id": before_swap})
        await session.commit()
    paused = []

    async def between() -> bool:
        paused.append(1)
        return True
    assert await partitions.delete_rows_of_deleted_teams(batch=10, between_batches=between) == 40
    assert len(paused) == 4


async def test_a_budget_spent_waiting_for_the_replica_stops_the_copy(before_swap, monkeypatch):
    """The replica never catches up: the wait ends with the budget, and no further batch follows."""
    async def lag() -> float:
        return 30.0

    async def a_replica() -> bool:
        return True
    monkeypatch.setattr(partitions, "replica_lag_seconds", lag)
    monkeypatch.setattr(partitions, "reads_a_replica", a_replica)
    out = await asyncio.wait_for(
        partitions.backfill(31, batch_rows=10, pause=0, max_seconds=1.5, max_replica_lag=5), timeout=5)
    assert (out["batches"], out["copied"], out["done"]) == (1, 10, False)
    assert out["replica_waits"] >= 1


async def test_a_spent_budget_stops_the_orphan_sweep_between_small_teams(before_swap):
    """Each team has fewer rows than a batch; the budget still counts after every one of them."""
    async with db.session_maker() as session:
        teams = [Org(name=f"gone{n}", slug=f"gone{n}") for n in range(3)]
        session.add_all(teams)
        await session.flush()
        for team in teams:
            await session.execute(_ROWS, {"org_id": team.id, "count": 5, "step": timedelta(seconds=1),
                                          "newest": utcnow_naive()})
        await session.commit()
        ids = [team.id for team in teams]
    await partitions.backfill(31, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        for model in ("callrecord", "org"):
            column = "id" if model == "org" else "org_id"
            await session.execute(text(f"DELETE FROM {model} WHERE {column} = ANY(:ids)"), {"ids": ids})
        await session.commit()
    out = await partitions.backfill(31, batch_rows=10, pause=0, max_seconds=0)
    assert (out["deleted_orphans"], out["batches"], out["done"]) == (5, 0, False)
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["deleted_orphans"] == 10


async def test_a_column_added_during_a_run_is_copied_from_the_next_batch_on(before_swap, monkeypatch):
    added = []

    async def lag() -> float:
        if not added:
            added.append(1)
            async with db.session_maker() as session:
                await session.execute(text("ALTER TABLE callrecord ADD COLUMN extra text DEFAULT 'x'"))
                await session.execute(text("ALTER TABLE callrecord_partitioned ADD COLUMN extra text"))
                await session.commit()
        return 0.0

    async def a_replica() -> bool:
        return True
    monkeypatch.setattr(partitions, "replica_lag_seconds", lag)
    monkeypatch.setattr(partitions, "reads_a_replica", a_replica)
    out = await partitions.backfill(31, batch_rows=10, pause=0, max_replica_lag=5)
    assert out["done"] and added
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned WHERE extra = 'x'") == 30


async def test_a_late_value_pass_stopped_after_every_step_gets_to_its_end(before_swap):
    """It looks back once, when it begins. A value that lands behind a stopped pass is still taken."""
    await partitions.backfill(31, batch_rows=10, pause=0)
    now = utcnow_naive()
    async with db.session_maker() as session:
        note = await partitions.staged_note(session)
        note[partitions.NOTE_LATE_VALUES_UPTO] = (now - timedelta(hours=1)).isoformat()
        await partitions._write_note(session, note)
    for minutes in range(5, 120, 10):
        await _task_ends(before_swap, f"ref-{40 - minutes // 10}", now - timedelta(minutes=minutes))
    for _ in range(9):
        assert not (await partitions.backfill(31, batch_rows=10, pause=0, max_seconds=0))["done"]
    # The pass is past the task that ended 55 minutes ago.
    async with db.session_maker() as session:
        reached = (await partitions.staged_note(session))[partitions.NOTE_LATE_VALUES_PASS]["at"]
        assert datetime.fromisoformat(reached) > now - timedelta(minutes=55)
        await session.execute(text("UPDATE callrecord SET hit = false WHERE call_ref = 'ref-35'"))
        await session.commit()
    # A run that is done has looked at all that ended before it began.
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["done"]
    assert await _scalar("SELECT count(*) FROM callrecord o JOIN callrecord_partitioned n USING (id) "
                         "WHERE o.hit IS DISTINCT FROM n.hit") == 0


async def test_a_copy_split_over_two_runs_takes_late_values_from_the_first_run_on(before_swap, monkeypatch):
    """The first run stops on its time budget before it looked for late values; the second is two days
    later. It looks back to when the first run began, not to its own start."""
    assert (await partitions.backfill(5, batch_rows=4, max_seconds=0, pause=0))["done"] is False
    await _task_ends(before_swap, "ref-38")
    later = utcnow_naive() + timedelta(days=2)
    monkeypatch.setattr(partitions, "utcnow_naive", lambda: later)
    assert (await partitions.backfill(5, batch_rows=4, pause=0))["done"] is True
    assert await _late("ref-38") == (True, "valid", 1234)


async def test_a_run_goes_on_above_the_noted_id_not_the_highest_copied_one(before_swap):
    """The highest copied id says nothing about the ids below it once an upgrade copied past an open
    writer and stopped; the note does. A build that did not write the note never copied such an id."""
    await partitions.backfill(31, batch_rows=10, pause=0)
    async with db.session_maker() as session:
        note = await partitions.staged_note(session)
        assert note[partitions.NOTE_COPIED_UPTO] == 40
        await partitions._write_note(session, {**note, partitions.NOTE_COPIED_UPTO: 30})
        await session.execute(text("DELETE FROM callrecord_partitioned WHERE id = 35"))
        await session.commit()
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["copied"] == 1
    async with db.session_maker() as session:
        note = await partitions.staged_note(session)
        assert note.pop(partitions.NOTE_COPIED_UPTO) == 40
        await partitions._write_note(session, note)
    out = await partitions.backfill(31, batch_rows=10, pause=0)
    assert (out["copied"], out["batches"]) == (0, 0)


async def test_a_second_backfill_while_one_runs_does_nothing(before_swap):
    async with db._engine.connect() as other:
        assert (await other.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                    {"k": partitions.BACKFILL_LOCK_KEY})).scalar_one()
        busy = await partitions.backfill(31, batch_rows=10, pause=0)
        await other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": partitions.BACKFILL_LOCK_KEY})
    assert busy["busy"] is True and busy["copied"] == 0
    assert await _scalar("SELECT count(*) FROM callrecord_partitioned") == 0
    assert (await partitions.backfill(31, batch_rows=10, pause=0))["copied"] == 40


def test_a_refused_backfill_exits_2(monkeypatch, capsys):
    async def refused(days, **options):
        return {"phase": None, "copied": 0, "done": False, "refused": "--max-replica-lag needs a read replica"}
    monkeypatch.setattr(partitions, "backfill", refused)
    assert worker.main(["admin", "callrecord-backfill", "--days", "31", "--max-replica-lag", "5"]) == 2
    assert "needs a read replica" in capsys.readouterr().err


def test_a_backfill_that_older_transactions_kept_waiting_exits_nonzero(monkeypatch, capsys):
    async def waiting(days, **options):
        return {"phase": "before_swap", "copied": 0, "done": False, "waiting": 2}
    monkeypatch.setattr(partitions, "backfill", waiting)
    assert worker.main(["admin", "callrecord-backfill", "--days", "31"]) == 1
    assert "2 transactions older than this run" in capsys.readouterr().err


def test_a_busy_backfill_exits_nonzero(monkeypatch, capsys):
    async def busy(days, **options):
        return {"phase": None, "copied": 0, "done": False, "busy": True}
    monkeypatch.setattr(partitions, "backfill", busy)
    assert worker.main(["admin", "callrecord-backfill", "--days", "31"]) == 1
    assert "another backfill is running" in capsys.readouterr().err
