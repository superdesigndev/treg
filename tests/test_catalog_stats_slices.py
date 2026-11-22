"""A corrected day is recounted in slices whose position survives the run that read them.

The measure of every case is one plain pass over the same rows (`_whole_recount`), and between two
slices the published bucket still counts every folded row: a half count is never visible.
"""

from __future__ import annotations

import asyncio
import logging
import random
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import event, select, text, update

from treg import audit
from treg.application import call_record_partitions as partitions
from treg.application import catalog_stats
from treg.domain.catalog import stats
from treg.domain.catalog import store as catalog_store
from treg.infra import db as db_module
from treg.infra.catalog_stat_dirty import mark_dirty
from treg.infra.db import reset_db, session_maker
from treg.models import CallRecord, EndpointDayStat, EndpointStatCursor, EndpointStatDirty
from tests.test_alembic_baseline import _alembic_config, _drop_everything, _upgrade_to

NOW = datetime(2026, 10, 15, 12)
MIDNIGHT = datetime(2026, 10, 14)
DAY = "2026-10-14"
BUSY, QUIET, OTHER = "test.slices.busy", "test.slices.quiet", "test.slices.other"
COUNTS = ("n", "ok", "bad", "hits", "hit_decided", "paid_hits", "free_misses", "latency_seen")


@pytest.fixture(autouse=True)
def slices_of_four(clients, monkeypatch):
    monkeypatch.setattr(catalog_stats, "SLICE_ROWS", 4)
    monkeypatch.setattr(catalog_store, "empty_is_failure", lambda _: False)


def _row(endpoint: str = BUSY, *, at: datetime = MIDNIGHT, **values) -> CallRecord:
    return CallRecord(**{"org_id": 1, "user_email": "synthetic@example.test", "tool_name": endpoint,
                         "method": "POST", "path": "/synthetic", "endpoint_id": endpoint,
                         "status_code": 200, "duration_ms": 100, "cost_observed_micro": 0,
                         "created_at": at, **values})


async def _insert(*rows: CallRecord) -> list[int]:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()
        return [row.id for row in rows]


async def _fold(at: datetime = NOW) -> None:
    result = await catalog_stats.refresh(session_maker, max_dirty_buckets=0, now=at)
    assert result["caught_up"]


async def _correct(ids: list[int], hit: bool = True, now: datetime = NOW) -> None:
    async with session_maker() as db:
        keys = set()
        for row_id in ids:
            row = (await db.execute(select(CallRecord).where(CallRecord.id == row_id))).scalar_one()
            row.hit, row.verdict = hit, "valid" if hit else "not_found"
            keys.add((row.endpoint_id, row.created_at.strftime("%Y-%m-%d")))
        await mark_dirty(db, keys, now=now)
        await db.commit()


async def _bucket(endpoint: str = BUSY, day: str = DAY) -> EndpointDayStat | None:
    async with session_maker() as db:
        return await db.get(EndpointDayStat, (endpoint, day))


async def _marker(endpoint: str = BUSY, day: str = DAY) -> EndpointStatDirty | None:
    async with session_maker() as db:
        return await db.get(EndpointStatDirty, (endpoint, day))


def _evidence(tally) -> dict:
    values = {name: getattr(tally, name) for name in COUNTS}
    if isinstance(tally, EndpointDayStat):
        return {**values, "last_ok": tally.last_ok_at, "latencies": sorted(tally.latency_sample),
                "verdicts": tally.verdicts}
    return {**values, "last_ok": tally.last_ok, "latencies": sorted(tally.latencies),
            "verdicts": tally.verdicts}


async def _whole_recount(endpoint: str = BUSY, day: str = DAY) -> dict:
    start = datetime.fromisoformat(day)
    async with session_maker() as db:
        cursor = await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID)
        rows = (await db.execute(select(CallRecord).where(
            CallRecord.endpoint_id == endpoint, CallRecord.created_at >= start,
            CallRecord.created_at < start + timedelta(days=1),
            CallRecord.id <= cursor.cursor_id))).scalars().all()
    tally = stats.Tally()
    for row in rows:
        tally.fold(status_code=row.status_code, created_at=row.created_at, duration_ms=row.duration_ms,
                   hit=row.hit, cost_observed_micro=row.cost_observed_micro, refused_by=row.refused_by,
                   verdict=row.verdict, outcome=row.outcome)
    return _evidence(tally)


async def _slice(endpoint: str = BUSY, day: str = DAY, at: datetime = NOW) -> bool | None:
    return await catalog_stats._repair_slice(session_maker, endpoint, day, at)


async def _finish(endpoint: str = BUSY, day: str = DAY) -> int:
    for slices in range(1, 200):
        if await _slice(endpoint, day):
            return slices
    raise AssertionError("the day was never replaced")


@contextmanager
def _slice_reads(callback=lambda parameters: None):
    """The recount statements sent while this is open; `callback` may raise to fail one."""
    engine, seen = session_maker.kw["bind"].sync_engine, []

    def before_execute(connection, cursor, statement, parameters, context, executemany):
        if "FROM callrecord" in statement and "callrecord.endpoint_id =" in statement:
            seen.append((statement, parameters))
            callback(parameters)

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)


def _slices_per_run(monkeypatch, count: int) -> dict:
    """Refresh arguments under which one run starts `count` slices."""
    ticks = iter(range(10**9))
    monkeypatch.setattr(catalog_stats, "time", SimpleNamespace(monotonic=lambda: next(ticks) % (count + 2)))
    return {"max_repair_seconds": count + 1}


async def _mixed_day() -> list[int]:
    """Ids out of time order, whole slices of one timestamp, refusals and every kind of evidence."""
    ids = []
    for n in range(26):
        at = MIDNIGHT + timedelta(hours=(n * 7) % 5, microseconds=n % 2)
        ids += await _insert(_row(
            at=at, status_code=(200, 200, 500, 422, 405)[n % 5], duration_ms=100 + n,
            hit=(True, None, False)[n % 3], cost_observed_micro=(0, 5000, None)[n % 3],
            refused_by="balance" if n % 6 == 4 else None, verdict=("valid", None)[n % 2]))
    return ids


async def test_recount_keeps_fallback_counts_across_slices_and_appends(clients):
    ids = await _insert(_row(), _row(call_ref="legacy:r1", status_code=502),
                        _row(call_ref="primary:r2", routed_fallback=False),
                        _row(), _row(routed_fallback=True))
    await _fold()
    await _correct(ids[:1])
    assert await _slice() is False
    await _insert(_row(status_code=503, routed_fallback=True))
    await _fold()
    await _finish()
    bucket = await _bucket()
    assert (bucket.n, bucket.ok, bucket.bad) == (6, 4, 2)
    assert (bucket.fallback_ok, bucket.fallback_bad) == (1, 2)


async def test_a_day_larger_than_a_run_finishes_and_equals_one_whole_recount(clients, monkeypatch):
    ids = await _mixed_day()
    await _fold()
    published = (await _bucket()).model_dump()
    await _correct(ids[::2])
    budget = _slices_per_run(monkeypatch, 2)

    with _slice_reads() as reads:
        for _ in range(3):
            result = await catalog_stats.refresh(session_maker, now=NOW, **budget)
            assert result["repaired"] == result["repair_failed"] == 0
            assert result["repair_pending"] == 1
            assert (await _bucket()).model_dump() == published
        assert (await catalog_stats.refresh(session_maker, now=NOW, **budget))["repaired"] == 1
    assert len(reads) == 7      # 26 rows, 4 at a time, none read twice
    assert _evidence(await _bucket()) == await _whole_recount()
    assert (await _bucket()).terminal_reconciled and await _marker() is None


async def test_a_day_of_one_timestamp_and_an_exactly_full_last_slice(clients):
    ids = await _insert(*[_row(duration_ms=n) for n in range(12)])
    await _fold()
    await _correct(ids[3:9])
    assert await _finish() == 4      # three full slices, then the empty one that ends the day
    assert _evidence(await _bucket()) == await _whole_recount()


async def test_a_slice_reads_no_more_rows_when_none_of_them_counts(clients):
    """Refused rows and rows the append pass has not folded take their place in a slice, so neither
    can make one slice as slow as the day."""
    ids = await _insert(_row(), *[_row(refused_by="balance", at=MIDNIGHT + timedelta(minutes=1))
                                  for _ in range(9)])
    await _fold()
    await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=2)) for _ in range(9)])
    await _correct(ids[:1])
    with _slice_reads() as reads:
        assert await _finish() == 5
    assert len(reads) == 5 and all("LIMIT" in statement for statement, _ in reads)
    assert (await _bucket()).n == (await _bucket()).hits == 1
    await _fold()
    assert (await _bucket()).n == 10 and _evidence(await _bucket()) == await _whole_recount()


async def test_rows_folded_between_slices_are_counted_exactly_once(clients):
    """Rows on both sides of the position, and more of them than one slice holds."""
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(10)])
    await _fold()
    await _correct(ids[:1])
    assert await _slice() is False
    await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n), duration_ms=200) for n in range(10)])
    await _fold()
    assert (await _bucket()).n == 20
    slices = [await _slice() for _ in range(4)]
    assert slices[-1] is False and (await _marker()).scan["after"] is None    # in the late rows
    await _insert(_row(at=MIDNIGHT, duration_ms=300))
    await _fold()
    await _finish()
    assert (await _bucket()).n == 21
    assert _evidence(await _bucket()) == await _whole_recount()


async def test_a_correction_during_a_scan_does_not_restart_it_and_stays_queued(clients, monkeypatch):
    clock = SimpleNamespace(now=NOW + timedelta(minutes=1))
    monkeypatch.setattr(catalog_stats, "utcnow_naive", lambda: clock.now)
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(10)])
    await _fold()
    await _correct(ids[:1])
    assert await _slice() is False
    clock.now += timedelta(minutes=1)
    await _correct([ids[1], ids[9]])       # one already counted, one still to come
    assert await _slice() is False and await _slice() is True
    bucket, marker = await _bucket(), await _marker()
    assert bucket.n == 10 and bucket.hits == 2      # ids[1] was read before it changed
    assert marker.revision == 2 and marker.scan is None
    assert marker.queued_at == NOW + timedelta(minutes=1), "aged from the start of the scan"
    await _finish()
    assert _evidence(await _bucket()) == await _whole_recount() and (await _bucket()).hits == 3
    assert await _marker() is None


async def test_a_failed_slice_keeps_the_ones_before_it(clients):
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(10)])
    await _fold()
    await _correct(ids)
    published = (await _bucket()).model_dump()
    reads = 0

    def fail_second(parameters):
        nonlocal reads
        reads += 1
        if reads == 2:
            raise TimeoutError("synthetic slice timeout")

    with _slice_reads(fail_second):
        result = await catalog_stats.refresh(session_maker, now=NOW)
    assert result["repair_failed"] == result["repair_pending"] == 1 and reads == 2
    marker = await _marker()
    assert marker.failures == 1 and marker.scan["tally"]["n"] == 4
    assert (await _bucket()).model_dump() == published
    with _slice_reads() as rest:
        assert (await catalog_stats.refresh(session_maker, now=marker.retry_at))["repaired"] == 1
    assert len(rest) == 2
    assert _evidence(await _bucket()) == await _whole_recount()


async def test_a_run_that_dies_between_slices_loses_nothing(clients):
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(10)])
    await _fold()
    await _correct(ids)
    published = (await _bucket()).model_dump()
    reads = 0

    def die_in_third(parameters):
        nonlocal reads
        reads += 1
        if reads == 3:
            raise asyncio.CancelledError

    with _slice_reads(die_in_third), pytest.raises(asyncio.CancelledError):
        await catalog_stats.refresh(session_maker, now=NOW)
    assert (await _bucket()).model_dump() == published
    assert (await _marker()).failures == 0
    with _slice_reads() as rest:
        assert (await catalog_stats.refresh(session_maker, now=NOW))["repaired"] == 1
    assert len(rest) == 1 and _evidence(await _bucket()) == await _whole_recount()


@pytest.mark.parametrize("change", ["a whole recount by the previous release", "a cursor set back",
                                    "a tally of another release"])
async def test_a_saved_scan_that_no_longer_fits_starts_again(clients, change):
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(6)])
    await _fold()
    await _correct(ids[:1])
    assert await _slice() is False
    scan = (await _marker()).scan
    async with session_maker() as db:
        if change == "a whole recount by the previous release":
            # It keeps a marker that changed under it, moves its age, and knows nothing of `scan`.
            await db.execute(update(EndpointStatDirty).values(queued_at=NOW + timedelta(minutes=5)))
        elif change == "a cursor set back":
            await db.execute(update(EndpointStatCursor).values(cursor_id=ids[-2]))
        else:
            scan["tally"].pop("bad")
            await db.execute(update(EndpointStatDirty).values(scan=scan))
        await db.commit()
    with _slice_reads() as reads:
        assert await _finish() == 2
    assert len(reads) == 2 and _evidence(await _bucket()) == await _whole_recount()


async def test_a_failing_day_waits_longer_each_time_is_reported_and_recovers(clients, caplog):
    """While it fails and after it recovers, other days keep getting corrections."""
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(6)])
    other = await _insert(_row(QUIET))
    await _fold()
    await _correct(ids)

    def fail_busy(parameters):
        if BUSY in (parameters.values() if isinstance(parameters, dict) else parameters):
            raise TimeoutError("synthetic slice timeout")

    at, waits, levels = NOW, [], []
    for failures in range(1, 9):
        await _correct(other, hit=failures % 2 == 0, now=at)
        caplog.clear()
        with _slice_reads(fail_busy) as reads:
            result = await catalog_stats.refresh(session_maker, now=at)
        assert result["repaired"] == result["repair_failed"] == result["repair_pending"] == 1
        assert failures == 1 or BUSY in str(reads[-1][1]), "a failing day goes last"
        marker = await _marker()
        assert marker.failures == failures and marker.queued_at == NOW
        assert result["repair_stuck"] == int(failures >= 5)
        assert result["repair_oldest_s"] == (at - NOW).total_seconds()
        record, = [r for r in caplog.records if "catalog day repair" in r.message]
        levels.append(record.levelno)
        assert record.message == (
            f"catalog day repair {'stuck' if failures >= 5 else 'deferred'}: endpoint={BUSY} "
            f"day={DAY} failures={failures} retry_at={marker.retry_at.isoformat()}")
        waits.append((marker.retry_at - at).total_seconds() / 60)
        at = marker.retry_at
    assert waits == [1, 2, 4, 8, 16, 30, 30, 30]
    assert levels == [logging.WARNING] * 4 + [logging.ERROR] * 4

    await _correct(other, now=at)
    result = await catalog_stats.refresh(session_maker, now=at)
    assert result["repaired"] == 2 and result["repair_stuck"] == result["repair_pending"] == 0
    assert _evidence(await _bucket()) == await _whole_recount()


async def test_one_saved_slice_ends_a_row_of_failures(clients):
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(6)])
    await _fold()
    await _correct(ids)
    async with session_maker() as db:
        await db.execute(update(EndpointStatDirty).values(failures=7))
        await db.commit()
    assert await _slice() is False
    assert (await _marker()).failures == 0


async def test_a_busy_day_leaves_the_others_their_share_of_a_run(clients, monkeypatch):
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(40)])
    others = await _insert(_row(QUIET), _row(OTHER))
    await _fold()
    await _correct(ids, now=NOW - timedelta(minutes=9))      # it has waited longest
    await _correct(others)
    result = await catalog_stats.refresh(session_maker, now=NOW, **_slices_per_run(monkeypatch, 4))
    assert result["repaired"] == 2 and result["repair_pending"] == 1
    assert (await _bucket(QUIET)).hits == (await _bucket(OTHER)).hits == 1
    assert (await _marker()).scan["tally"]["n"] == 8


async def test_days_that_fill_every_run_keep_out_neither_new_ones_nor_a_failing_one(clients, monkeypatch):
    """Two busy days are always due and one run serves two days: whoever waited longest is next."""
    busy = [BUSY, OTHER]
    ids = await _insert(*[_row(ep, at=MIDNIGHT + timedelta(minutes=n)) for ep in busy for n in range(40)])
    late = await _insert(_row(QUIET), _row("test.slices.failing"))
    await _fold()
    await _correct(ids)
    await _correct(late, now=NOW + timedelta(seconds=1))
    async with session_maker() as db:
        await db.execute(update(EndpointStatDirty).where(
            EndpointStatDirty.endpoint_id == "test.slices.failing").values(failures=9))
        await db.commit()
    for run in range(1, 4):
        await catalog_stats.refresh(session_maker, now=NOW + timedelta(minutes=5 * run),
                                    max_dirty_buckets=2, **_slices_per_run(monkeypatch, 2))
    assert await _marker("test.slices.failing") is None and await _marker(QUIET) is None


@pytest.mark.parametrize("seed", range(6))
async def test_any_order_of_calls_corrections_and_slices_ends_in_the_whole_recount(clients, seed):
    rng = random.Random(seed)

    def call() -> CallRecord:
        return _row(at=MIDNIGHT + timedelta(minutes=rng.randrange(4)), duration_ms=rng.randrange(900),
                    status_code=rng.choice([200, 200, 200, 500, 422]), hit=rng.choice([None, True, False]),
                    refused_by=rng.choice([None, None, None, "balance"]))

    ids = await _insert(*[call() for _ in range(30)])
    await _fold()
    await _correct(ids[:3])
    replaced = 0
    for _ in range(60):
        step = rng.random()
        if step < 0.2:
            ids += await _insert(*[call() for _ in range(rng.randrange(1, 9))])
        elif step < 0.35:
            await _correct(rng.sample(ids, 3), hit=rng.random() < 0.5)
        elif step < 0.5:
            await _fold()
        else:
            replaced += bool(await _slice())
        # Whatever the state of the scan, the published day counts each folded call once.
        assert (await _bucket()).n == (await _whole_recount())["n"]
    await _fold()
    while await _marker() is not None:
        replaced += bool(await _slice())
    assert replaced >= 2 and _evidence(await _bucket()) == await _whole_recount()


@pytest.fixture
def postgres():
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")


async def test_runs_at_once_share_one_scan(clients, postgres):
    """Three workers, an append pass and audit corrections, each in its own transactions."""
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n % 7)) for n in range(60)])
    await _fold()
    await _correct(ids[:5])

    async def traffic():
        for n in range(10):
            new = await _insert(_row(at=MIDNIGHT + timedelta(minutes=n)))
            await _correct([ids[n], *new], hit=n % 2 == 0)
            await asyncio.sleep(0.005)

    with _slice_reads() as reads:
        results = await asyncio.gather(
            traffic(), *[catalog_stats.refresh(session_maker, now=NOW) for _ in range(3)])
    assert sum(result["repair_failed"] for result in results[1:]) == 0 and len(reads) >= 16
    assert (await _bucket()).n == (await _whole_recount())["n"]
    await catalog_stats.refresh(session_maker, now=NOW)
    assert _evidence(await _bucket()) == await _whole_recount() and await _marker() is None


@pytest.fixture
async def migrated(postgres):
    """The schema of the migrations: there `callrecord` is partitioned by week."""
    await audit.drain()
    await _drop_everything()
    try:
        yield
    finally:
        await _drop_everything()
        await reset_db()


async def _explain(statement: str, parameters, *, generic: bool) -> list[dict]:
    """The scans of one captured statement. A run repeats it on one connection, so PostgreSQL may
    plan it without looking at the values (`generic`)."""
    values = ", ".join(str(value) if isinstance(value, int) else f"'{value}'" for value in parameters)
    async with session_maker() as db:
        await db.execute(text(f"SET LOCAL plan_cache_mode = force_{'generic' if generic else 'custom'}_plan"))
        await catalog_stats._stop_at_limit(db)
        await db.execute(text("SET LOCAL enable_seqscan = off"))    # cheaper only on a small table
        raw = (await db.connection()).sync_connection.connection.driver_connection
        await raw.execute(f"PREPARE slice AS {statement}")
        plan = await raw.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE slice ({values})")
        await raw.execute("DEALLOCATE slice")
    scans, nodes = [], [plan[0]["Plan"]]
    while nodes:
        node = nodes.pop()
        nodes += node.get("Plans", [])
        if "Relation Name" in node and node["Actual Loops"]:
            scans.append(node)
    return scans


async def test_days_on_both_sides_of_a_week_border(migrated):
    """Partitions begin on Monday at midnight, so a day is in one of them, and a slice reads only it
    through the endpoint's own index. The last read goes on into the weeks after it."""
    await _upgrade_to("head")
    sunday, monday = date(2026, 10, 11), date(2026, 10, 12)
    await partitions.ensure([sunday, monday])
    border, tick = datetime(2026, 10, 12), timedelta(microseconds=1)
    ids = await _insert(*[_row(at=at, duration_ms=n) for at in (border - tick, border) for n in range(6)])
    async with session_maker() as db:       # both weeks hold many calls of other endpoints
        await db.execute(text(
            "INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind, client, "
            "call_ref, budget_dim, budget_val, created_at, cached, endpoint_id) "
            "SELECT 1, 'synthetic@example.test', 'x', 'POST', '/', 200, 'call', '', 'other-' || n, '', '', "
            "CAST(:border AS timestamp) + (n - 5000) * interval '30 seconds', false, 'test.slices.' || n % 50 "
            "FROM generate_series(1, 10000) AS n"), {"border": border})
        await db.commit()
    await _fold()
    await _correct(ids[:12])
    async with session_maker() as db:
        await db.execute(text("ANALYZE callrecord"))
        await db.commit()
    for day in (sunday, monday):
        with _slice_reads() as reads:
            assert await _slice(day=str(day)) is False
            late = await _insert(_row(at=datetime.combine(day, datetime.min.time()), hit=True))
            await _fold()
            assert await _finish(day=str(day)) == 1
        assert len(reads) == 3 and late
        bucket = await _bucket(day=str(day))
        assert bucket.n == bucket.hits == 7
        assert _evidence(bucket) == await _whole_recount(day=str(day))
        week = f"callrecord_w{day - timedelta(days=day.weekday()):%Y%m%d}"
        for (statement, parameters), column in zip(reads, ("created_at", "created_at", "id"), strict=True):
            for generic in (False, True):
                scans = await _explain(statement, parameters, generic=generic)
                tables = {scan["Relation Name"] for scan in scans}
                assert min(tables) == week and (column == "id" or tables == {week})
                assert all(scan["Index Name"] == f"{scan['Relation Name']}_endpoint_id_{column}_idx"
                           for scan in scans)


async def test_an_old_position_with_many_later_rows_finishes_in_slices(clients):
    """Calls of other days that came after the scan began take their place in the slices too."""
    ids = await _insert(*[_row(at=MIDNIGHT + timedelta(minutes=n)) for n in range(6)])
    await _fold()
    await _correct(ids)
    assert await _slice() is False
    await _insert(*[_row(at=MIDNIGHT + timedelta(days=1, minutes=n)) for n in range(21)],
                  _row(at=MIDNIGHT + timedelta(hours=23)),
                  *[_row(at=MIDNIGHT - timedelta(minutes=n + 1)) for n in range(9)])
    await _fold()
    with _slice_reads() as reads:
        assert await _finish() == 8
    assert len(reads) == 9      # the rest of the day, then 31 later calls
    assert (await _bucket()).n == 7 and _evidence(await _bucket()) == await _whole_recount()


async def test_a_slice_reads_at_most_its_limit_when_the_statistics_are_old(migrated):
    """The planner has not seen the later calls, some of them in the next week."""
    await _upgrade_to("head")
    sunday = date(2026, 10, 11)
    await partitions.ensure([sunday, date(2026, 10, 12)])
    start = datetime(2026, 10, 11)
    ids = await _insert(*[_row(at=start + timedelta(minutes=n)) for n in range(6)])

    async def later(endpoint: str, count: int, since: datetime) -> None:
        async with session_maker() as db:
            await db.execute(text(
                "INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind, "
                "client, call_ref, budget_dim, budget_val, created_at, cached, endpoint_id) "
                "SELECT 1, 'synthetic@example.test', 'x', 'POST', '/', 200, 'call', '', "
                ":endpoint || n, '', '', CAST(:start AS timestamp) + n * interval '1 minute', false, "
                ":endpoint || CASE WHEN :endpoint = 'other' THEN n % 50 || '' ELSE '' END "
                "FROM generate_series(1, :count) AS n"), {"endpoint": endpoint, "start": since, "count": count})
            await db.commit()

    await later("other", 5000, start)
    async with session_maker() as db:
        await db.execute(text("ANALYZE callrecord"))
        await db.commit()
    await _fold()
    await _correct(ids)
    assert await _slice(day=str(sunday)) is False
    await later(BUSY, 3000, start + timedelta(hours=23, minutes=50))
    await _fold()
    with _slice_reads() as reads:
        while (await _marker(day=str(sunday))).scan["after"] is not None:
            assert await _slice(day=str(sunday)) is False
    for statement, parameters in (reads[0], reads[-1]):
        for generic in (False, True):
            scans = await _explain(statement, parameters, generic=generic)
            read = sum(scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0) for scan in scans)
            assert read <= catalog_stats.SLICE_ROWS + len(scans) + 1    # each index is one row ahead


async def test_the_columns_are_added_beside_the_previous_release_and_taken_away(migrated):
    old_insert = text("INSERT INTO endpointstatdirty (endpoint_id, day, revision, queued_at, retry_at) "
                      "VALUES (:endpoint, :day, 1, now(), now()) "
                      "ON CONFLICT (endpoint_id, day) DO UPDATE SET revision = endpointstatdirty.revision + 1")
    await _upgrade_to("0169")
    async with session_maker() as db:
        await db.execute(old_insert, {"endpoint": BUSY, "day": DAY})
        node = (await db.execute(text("SELECT pg_relation_filenode('endpointstatdirty')"))).scalar_one()
        await db.commit()
    await db_module._engine.dispose()
    await _upgrade_to("0170")
    async with session_maker() as db:
        for endpoint in (BUSY, QUIET):      # the previous release keeps marking days
            await db.execute(old_insert, {"endpoint": endpoint, "day": DAY})
        await db.commit()
        assert (await db.execute(text("SELECT pg_relation_filenode('endpointstatdirty')"))).scalar_one() \
            == node, "the table is not rewritten"
    assert ((await _marker()).revision, (await _marker()).failures, (await _marker()).scan) == (2, 0, None)
    assert ((await _marker(QUIET)).failures, (await _marker(QUIET)).scan) == (0, None)
    await db_module._engine.dispose()
    await asyncio.to_thread(command.downgrade, _alembic_config(), "0169")
    async with session_maker() as db:
        await db.execute(old_insert, {"endpoint": BUSY, "day": DAY})
        assert (await db.execute(text("SELECT revision FROM endpointstatdirty WHERE endpoint_id = :e"),
                                 {"e": BUSY})).scalar_one() == 3
        await db.rollback()
