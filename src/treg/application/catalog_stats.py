"""Fold `callrecord` into per-endpoint, per-day reliability buckets (`EndpointDayStat`).

Why this exists: the catalog's "does it still work, how fast" numbers were computed on demand by
`domain.catalog.stats.observed`, a thirty-day aggregate over the audit table run by every web
process whenever its cache expired or started cold. The `treg-worker catalog stats` cron consumes
that evidence incrementally, and cache refreshes read only bounded UTC day buckets per endpoint.

How it walks the table: by primary key from a persisted cursor, never by `created_at` (the audit
table has no bare `created_at` index, and does not need one for this). Rows younger than `LAG`
are left for the next run: an audit insert commits a few seconds after its `created_at`, and the
ids are handed out at insert, so a row that is still uncommitted when a run passes its id is
always younger than the lag and everything from the first young row onward is deferred. Audit is
lossy by design (`audit.py` sheds rows under load), so the one remaining race, a row queued for
longer than the lag before its insert, only ever undercounts a day by a row it already might have
lost. The first run starts at the id of the first row inside the window, found by bisection on
the primary key so the backfill never scans a row older than the window. Readers use only complete,
recent folds; an unavailable worker never authorizes a live audit-table aggregate.

Late terminal corrections are coalesced in `EndpointStatDirty`. Each repair replaces one UTC day
bucket, under the same cursor lock as the append fold, and includes only already-folded ids.
Old mutable buckets are seeded for repair before readers trust their terminal evidence.

A repair reads its day in slices of `SLICE_ROWS`, by `(created_at, id)` and up to the id the append
cursor had when the scan started, then the rows appended since. Each slice is a transaction that
saves the position and the counts on the marker, so a day of any size finishes and a stopped run
loses one slice; the published bucket is replaced once, when the whole day is read. A correction
during a scan does not restart it: its marker stays for the next scan. Days take turns slice by
slice within the pass budget. A failed slice is tried again after a wait that doubles up to
`catalog_stat_dirty.RETRY_MAX_S`, behind the healthy days, and never stops being tried; from
`STUCK_AFTER_FAILURES` in a row the log line is an ERROR.

The append fold also counts the provider's 429s on treg's shared key: `EndpointRefusalHour` per team
and hour, and from it `EndpointDayStat.limited`. A repair leaves those columns alone, because a late
correction never changes a 429.

This module is the only runtime writer of `endpointdaystat`; it and `catalog_stats_clickhouse`, which
counts whole days in an operator's ClickHouse instead and stores them through `replace_day`, write
`endpointstatcursor`. Audit marks dirty buckets; this worker acknowledges them after replacement, in
the same transaction.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta

from sqlalchemy import case, delete, func, literal, select, text, tuple_, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from . import call_events as call_events_app
from ..domain.catalog import results, stats
from ..domain.catalog import store as catalog_store
from ..domain.money.tag_rollup import live_orgs
from ..infra import catalog_stat_dirty
from ..infra.db import session_maker
from ..models import (
    CallRecord, EndpointDayStat, EndpointRefusalHour, EndpointStatCursor, EndpointStatDirty, RoutedCostDay,
)
from ..timeutil import utcnow_naive
from .call_record_partitions import whole_from

CURSOR_ID = "callrecord"
LAG = timedelta(seconds=60)      # how late an audit commit may be
BATCH_ROWS = 5_000
MAX_DIRTY_BUCKETS = 20
MAX_REPAIR_SECONDS = 60.0
BUCKET_TIMEOUT_S = 10.0          # for one slice of a day
SLICE_ROWS = 5_000
STUCK_AFTER_FAILURES = 5
_WRITE_ROWS = 500
log = logging.getLogger("treg.catalog")


def _insert(db: AsyncSession):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


def _day(at: datetime) -> str:
    return at.strftime("%Y-%m-%d")


def _tally_of(row: EndpointDayStat) -> stats.Tally:
    return stats.Tally(n=row.n, ok=row.ok, bad=row.bad, fallback_ok=row.fallback_ok,
                       fallback_bad=row.fallback_bad, last_ok=row.last_ok_at, hits=row.hits,
                       hit_decided=row.hit_decided, paid_hits=row.paid_hits,
                       free_misses=row.free_misses, latency_seen=row.latency_seen,
                       latencies=list(row.latency_sample or []), verdicts=dict(row.verdicts or {}))


def _is_utility(endpoint_id: str) -> bool:
    cat = catalog_store.load()
    return (cat.by_id.get(cat.id_of(endpoint_id)) or {}).get("kind") == "utility"


async def _store_tally(db: AsyncSession, endpoint_id: str, day: str, tally: stats.Tally,
                       at: datetime, *, terminal_reconciled: bool) -> None:
    values = dict(endpoint_id=endpoint_id, day=day, n=tally.n, ok=tally.ok, bad=tally.bad,
                  fallback_ok=tally.fallback_ok, fallback_bad=tally.fallback_bad,
                  last_ok_at=tally.last_ok, hits=tally.hits, hit_decided=tally.hit_decided,
                  paid_hits=tally.paid_hits, free_misses=tally.free_misses,
                  latency_seen=tally.latency_seen, latency_sample=tally.latencies,
                  verdicts=tally.verdicts, updated_at=at,
                  terminal_reconciled=terminal_reconciled)
    stmt = _insert(db)(EndpointDayStat).values(**values)
    await db.execute(stmt.on_conflict_do_update(
        index_elements=["endpoint_id", "day"],
        set_={k: getattr(stmt.excluded, k) for k in values if k not in ("endpoint_id", "day")}))


async def _add_costs(db: AsyncSession, costs: dict[tuple[str, str, int], list[int]]) -> None:
    """Add one batch's routed cost evidence to its day rows. The cursor lock serializes runs, and the
    cursor moves in the same transaction, so a row is added once."""
    for (endpoint_id, day, org_id), (calls, hits, charged) in sorted(costs.items()):
        stmt = _insert(db)(RoutedCostDay).values(endpoint_id=endpoint_id, day=day, org_id=org_id,
                                                 calls=calls, hits=hits, charged_micro=charged)
        await db.execute(stmt.on_conflict_do_update(
            index_elements=["endpoint_id", "day", "org_id"],
            set_={"calls": RoutedCostDay.calls + stmt.excluded.calls,
                  "hits": RoutedCostDay.hits + stmt.excluded.hits,
                  "charged_micro": RoutedCostDay.charged_micro + stmt.excluded.charged_micro}))


async def _add_refusals(db: AsyncSession, refused: dict[tuple[str, str, int, int], int]) -> None:
    """Add one batch's provider refusals to their team-hour rows, once each like `_add_costs`. The
    caller holds the team rows: a deletion takes these rows only after its team row
    (`ORG_ROWS_AFTER_GUARD_ONLY`), so both lock in the same order."""
    if not refused:
        return
    stmt = _insert(db)(EndpointRefusalHour).values([
        dict(endpoint_id=endpoint_id, day=day, hour=hour, org_id=org_id, n=n)
        for (endpoint_id, day, hour, org_id), n in sorted(refused.items())])
    await db.execute(stmt.on_conflict_do_update(
        index_elements=["endpoint_id", "day", "hour", "org_id"],
        set_={"n": EndpointRefusalHour.n + stmt.excluded.n}))


async def _lock_teams(db: AsyncSession, orgs: set[int]) -> set[int]:
    """The teams of `orgs` that still exist, locked against deletion until the commit; the routed cost
    rows of the others are removed.

    The cost rows first, the team rows last, as `tag_rollup.replace_day` does: a deletion that
    removed the team row first loses the team's rows here; one that comes after waits on the lock
    taken here and deletes them in its pass after the team row."""
    live = await live_orgs(db, orgs, lock=True) if orgs else set()
    if gone := sorted(orgs - live):
        await db.execute(delete(RoutedCostDay).where(RoutedCostDay.org_id.in_(gone)))
    return live


async def _store_refusals(db: AsyncSession, keys: set[tuple[str, str]]) -> None:
    """Recount `limited` and `limited_teams` of these endpoint-days from their team-hour rows.
    Neither goes down: after a prune or a team's deletion the rows left are only a part of the day."""
    if not keys:
        return
    cap = stats.REFUSAL_HOUR_CAP
    counted = (await db.execute(select(
        EndpointRefusalHour.endpoint_id, EndpointRefusalHour.day,
        func.sum(case((EndpointRefusalHour.n > cap, cap), else_=EndpointRefusalHour.n)),
        func.count(EndpointRefusalHour.org_id.distinct()),
    ).where(tuple_(EndpointRefusalHour.endpoint_id, EndpointRefusalHour.day).in_(sorted(keys)))
     .group_by(EndpointRefusalHour.endpoint_id, EndpointRefusalHour.day))).all()
    for endpoint_id, day, limited, teams in counted:
        await db.execute(update(EndpointDayStat).where(
            EndpointDayStat.endpoint_id == endpoint_id, EndpointDayStat.day == day,
        ).values({column: case((column < value, value), else_=column) for column, value in (
            (EndpointDayStat.limited, limited), (EndpointDayStat.limited_teams, teams))}))


async def prune(session_factory, at: datetime, watermark: datetime | None) -> None:
    """Drop the days before the window (plus the day the window's instant falls in), which nobody
    reads again. In a transaction that holds no team row: a team's deletion locks its cost rows, these
    old ones too, before its team row."""
    async with session_factory() as db:
        await db.execute(delete(EndpointDayStat).where(EndpointDayStat.day < stats.window_days(at)))
        await db.execute(delete(RoutedCostDay).where(RoutedCostDay.day < stats.window_days(at)))
        if watermark is not None:   # not the clock: a fold that is behind still needs its days
            await db.execute(delete(EndpointRefusalHour).where(
                EndpointRefusalHour.day < _day(watermark - timedelta(days=1))))
        await db.commit()


@dataclass
class DayCounts:
    """Everything the fold keeps of one UTC day, counted from the whole day."""

    tallies: dict[str, stats.Tally] = field(default_factory=dict)
    refusals: dict[str, tuple[int, int]] = field(default_factory=dict)   # (limited, limited_teams)
    costs: dict[tuple[str, int], tuple[int, int, int]] = field(default_factory=dict)   # by endpoint and team

    @property
    def calls(self) -> int:
        return sum(tally.n for tally in self.tallies.values())


_COUNTED = ("n", "ok", "bad", "last_ok_at", "hits", "hit_decided", "paid_hits", "free_misses",
            "latency_seen", "verdicts", "fallback_ok", "fallback_bad", "limited", "limited_teams")


def _counted(tally: stats.Tally, refusals: tuple[int, int]) -> tuple:
    return (tally.n, tally.ok, tally.bad, tally.last_ok, tally.hits, tally.hit_decided, tally.paid_hits,
            tally.free_misses, tally.latency_seen, tally.verdicts, tally.fallback_ok, tally.fallback_bad, *refusals)


async def stored_day(db: AsyncSession, day: str) -> DayCounts:
    """The day as it is stored, without its latency samples."""
    counts = DayCounts()
    for (endpoint_id, n, ok, bad, last_ok, hits, decided, paid, free, seen, verdicts,
         fallback_ok, fallback_bad, limited, teams) in (
            await db.execute(select(EndpointDayStat.endpoint_id, *(getattr(EndpointDayStat, c) for c in _COUNTED))
                             .where(EndpointDayStat.day == day))).all():
        counts.tallies[endpoint_id] = stats.Tally(
            n=n, ok=ok, bad=bad, last_ok=last_ok, hits=hits, hit_decided=decided, paid_hits=paid,
            free_misses=free, latency_seen=seen, verdicts=dict(verdicts or {}),
            fallback_ok=fallback_ok, fallback_bad=fallback_bad)
        if limited or teams:
            counts.refusals[endpoint_id] = (limited, teams)
    for endpoint_id, org_id, calls, hits, charged in (await db.execute(select(
            RoutedCostDay.endpoint_id, RoutedCostDay.org_id, RoutedCostDay.calls, RoutedCostDay.hits,
            RoutedCostDay.charged_micro).where(RoutedCostDay.day == day))).all():
        counts.costs[endpoint_id, org_id] = (calls, hits, charged)
    return counts


async def stored_calls(db: AsyncSession, day: str) -> int:
    return (await db.execute(select(func.sum(EndpointDayStat.n)).where(EndpointDayStat.day == day))).scalar() or 0


async def has_calls(db: AsyncSession, day: datetime, upto: int) -> bool:
    """Whether `callrecord` has a call of that day, up to that id, that counts."""
    return (await db.execute(select(CallRecord.id).where(
        CallRecord.id <= upto, CallRecord.created_at >= day, CallRecord.created_at < day + timedelta(days=1),
        CallRecord.endpoint_id != "", CallRecord.refused_by.is_(None)).limit(1))).scalar() is not None


async def replace_day(db: AsyncSession, day: str, new: DayCounts, at: datetime) -> int:
    """Make the day's rows say `new`, writing only what differs. The caller holds the cursor lock and
    commits. Returns how many endpoints were written."""
    old = await stored_day(db, day)
    none = (0, 0)
    unreconciled = set((await db.execute(select(EndpointDayStat.endpoint_id).where(
        EndpointDayStat.day == day, EndpointDayStat.terminal_reconciled.is_(False)))).scalars())
    changed = [endpoint_id for endpoint_id, tally in sorted(new.tallies.items())
               if endpoint_id not in old.tallies or endpoint_id in unreconciled
               or _counted(tally, new.refusals.get(endpoint_id, none))
               != _counted(old.tallies[endpoint_id], old.refusals.get(endpoint_id, none))]
    rows = [dict(zip(_COUNTED, _counted(new.tallies[i], new.refusals.get(i, none)), strict=True),
                 endpoint_id=i, day=day, latency_sample=new.tallies[i].latencies, updated_at=at,
                 terminal_reconciled=True) for i in changed]
    await _upsert(db, EndpointDayStat, ("endpoint_id", "day"), rows)
    gone = sorted(old.tallies.keys() - new.tallies.keys())
    for start in range(0, len(gone), _WRITE_ROWS):
        await db.execute(delete(EndpointDayStat).where(
            EndpointDayStat.day == day, EndpointDayStat.endpoint_id.in_(gone[start:start + _WRITE_ROWS])))
    costs = {key: value for key, value in sorted(new.costs.items()) if old.costs.get(key) != value}
    await _upsert(db, RoutedCostDay, ("endpoint_id", "day", "org_id"), [
        dict(endpoint_id=endpoint_id, day=day, org_id=org_id, calls=calls, hits=hits, charged_micro=charged)
        for (endpoint_id, org_id), (calls, hits, charged) in costs.items()])
    dropped = sorted(old.costs.keys() - new.costs.keys())
    for start in range(0, len(dropped), _WRITE_ROWS):
        await db.execute(delete(RoutedCostDay).where(RoutedCostDay.day == day, tuple_(
            RoutedCostDay.endpoint_id, RoutedCostDay.org_id).in_(dropped[start:start + _WRITE_ROWS])))
    await _lock_teams(db, {org_id for _, org_id in costs})
    return len(changed)


async def _upsert(db: AsyncSession, model, key: tuple[str, ...], rows: list[dict]) -> None:
    for start in range(0, len(rows), _WRITE_ROWS):
        stmt = _insert(db)(model).values(rows[start:start + _WRITE_ROWS])
        await db.execute(stmt.on_conflict_do_update(
            index_elements=list(key), set_={k: getattr(stmt.excluded, k) for k in rows[0] if k not in key}))


async def _seed_corrections(session_factory, at: datetime) -> None:
    """Queue legacy mutable buckets without scanning CallRecord or re-marking existing work."""
    cat = catalog_store.load()
    mutable = cat.recorded_as(eid for eid, ep in cat.by_id.items() if ep.get("async") and eid in cat.adapters)
    async with session_factory() as db:
        state = (await db.execute(select(EndpointStatCursor).where(
            EndpointStatCursor.id == CURSOR_ID).with_for_update())).scalar_one_or_none()
        if state is None:
            return
        oldest, whole = stats.window_days(at), await whole_from(db)
        if whole:      # a day before that keeps the counts it has
            oldest = max(oldest, _day(whole))
        await catalog_stat_dirty.prune(db, oldest)
        await catalog_stat_dirty.seed_legacy(db, mutable, oldest, at)
        await db.commit()


def _new_scan(marker: EndpointStatDirty, cursor_id: int) -> dict:
    return {"queued_at": marker.queued_at.isoformat(), "revision": marker.revision,
            "started_at": utcnow_naive().isoformat(), "upto": cursor_id,
            "after": [datetime.fromisoformat(marker.day).isoformat(), 0], "tally": asdict(stats.Tally())}


async def _stop_at_limit(db: AsyncSession) -> None:
    """Make this transaction's slice reads walk an index in order. PostgreSQL's statistics lag behind
    the newest ids; expecting few rows there it reads every match and sorts, and only then applies
    the LIMIT that is to bound the read."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT set_config('enable_sort', 'off', true), "
                              "set_config('enable_bitmapscan', 'off', true)"))


def _can_resume(scan: dict | None, marker: EndpointStatDirty, cursor_id: int) -> bool:
    """A saved scan is good while nothing replaced the day since it started (that moves the marker's
    `queued_at`), the fold cursor was not set back below it, and a tally still has the same fields."""
    return (scan is not None and scan["queued_at"] == marker.queued_at.isoformat()
            and scan["upto"] <= cursor_id
            and scan["tally"].keys() == {f.name for f in fields(stats.Tally)})


async def _repair_slice(session_factory, endpoint_id: str, day: str, at: datetime) -> bool | None:
    """Read the next slice of a marked day. True: the day is read and replaced. False: the slice is
    saved and there is more to read. None: there is nothing to repair.

    The whole state of a scan is on the marker and is loaded under the cursor lock, so overlapping
    runs continue one scan and a run that dies loses one slice."""
    async with session_factory() as db:
        state = (await db.execute(select(EndpointStatCursor).where(
            EndpointStatCursor.id == CURSOR_ID).with_for_update())).scalar_one_or_none()
        if state is None:
            return None
        marker = await db.get(EndpointStatDirty, (endpoint_id, day))
        if marker is None or marker.retry_at > at:
            return None
        scan = marker.scan if _can_resume(marker.scan, marker, state.cursor_id) \
            else _new_scan(marker, state.cursor_id)
        upto, after = scan["upto"], scan["after"]
        last_ok = scan["tally"]["last_ok"]
        tally = stats.Tally(**{**scan["tally"], "last_ok": last_ok and datetime.fromisoformat(last_ok)})
        start = datetime.fromisoformat(day)
        end = start + timedelta(days=1)
        empty_fails = catalog_store.empty_is_failure(endpoint_id)
        hit_from = results.hit_source(endpoint_id)

        async def fold(limit_to_id: int, *where, order_by) -> list:
            # LIMIT counts every row it reads: a refused or not yet folded row, or one of another
            # day, is left out here and not in SQL, where a long run of them would make one slice as
            # slow as a whole day.
            # Source rows are not locked: audit owns their corrections and must not wait for a scan.
            rows = (await db.execute(select(
                CallRecord.id, CallRecord.created_at, CallRecord.status_code, CallRecord.duration_ms,
                CallRecord.hit, CallRecord.cost_observed_micro, CallRecord.refused_by,
                CallRecord.verdict, CallRecord.outcome, CallRecord.call_ref, CallRecord.routed_fallback,
            ).where(CallRecord.endpoint_id == endpoint_id, *where)
             .order_by(*order_by).limit(SLICE_ROWS))).all()
            for (row_id, created_at, status_code, duration_ms, hit, cost, refused_by, verdict,
                 outcome, call_ref, routed_fallback) in rows:
                if row_id <= limit_to_id and start <= created_at < end:
                    tally.fold(status_code=status_code, created_at=created_at, duration_ms=duration_ms,
                               hit=hit, cost_observed_micro=cost, refused_by=refused_by, verdict=verdict,
                               empty_fails=empty_fails, outcome=outcome, hit_from=hit_from,
                               call_ref=call_ref, routed_fallback=routed_fallback)
            return rows

        await _stop_at_limit(db)
        more = False
        if after is not None:
            after_at, after_id = datetime.fromisoformat(after[0]), after[1]
            rows = await fold(
                upto, CallRecord.created_at >= start, CallRecord.created_at < end, tuple_(CallRecord.created_at, CallRecord.id) > tuple_(
                    literal(after_at, CallRecord.created_at.type), literal(after_id, CallRecord.id.type)),
                order_by=(CallRecord.created_at, CallRecord.id))
            more = len(rows) == SLICE_ROWS
            after = [rows[-1].created_at.isoformat(), rows[-1].id] if more else None
        if not more and upto < state.cursor_id:
            # The append pass counted these into the day while the scan ran. The time bound only spares
            # the partitions of earlier weeks: inside a partition it leaves out no row.
            week = start - timedelta(days=start.weekday())
            rows = await fold(state.cursor_id, CallRecord.created_at >= week, CallRecord.id > upto, CallRecord.id <= state.cursor_id,
                              order_by=(CallRecord.id,))
            more = len(rows) == SLICE_ROWS
            upto = rows[-1].id if more else state.cursor_id
        if more:
            await catalog_stat_dirty.save_scan(db, endpoint_id, day, at=at, scan={
                **scan, "upto": upto, "after": after,
                "tally": {**asdict(tally), "last_ok": tally.last_ok and tally.last_ok.isoformat()}})
            await db.commit()
            return False
        # `callrecord` may have been replaced since the pass chose this day.
        whole = await whole_from(db)
        if whole and start < whole:
            await db.rollback()
            return None
        await _store_tally(db, endpoint_id, day, tally, at, terminal_reconciled=True)
        # UPDATE + mark is one audit transaction. A marker changed since the scan started is
        # retained, aged from that start; an upsert waiting on this DELETE recreates it after our
        # commit.
        await catalog_stat_dirty.acknowledge(db, endpoint_id, day, scan["revision"], at=at,
                                             scanned_at=datetime.fromisoformat(scan["started_at"]))
        await db.commit()
    return True


async def _due(db: AsyncSession, at: datetime, limit: int) -> deque[tuple[str, str]]:
    """The days to work on, least recently served first and failing ones last. A failing day still
    has a place when healthy ones alone would fill the run, or it could never recover."""
    async def pick(failing: bool) -> list[tuple[str, str]]:
        return [(endpoint_id, day) for endpoint_id, day in (await db.execute(
            select(EndpointStatDirty.endpoint_id, EndpointStatDirty.day)
            .where(EndpointStatDirty.retry_at <= at, EndpointStatDirty.day >= stats.window_days(at),
                   EndpointStatDirty.failures > 0 if failing else EndpointStatDirty.failures == 0)
            .order_by(EndpointStatDirty.retry_at, EndpointStatDirty.endpoint_id, EndpointStatDirty.day)
            .limit(limit))).all()]
    healthy, failing = await pick(False), await pick(True)
    return deque((healthy[:limit - 1] + failing)[:limit] if failing else healthy)


async def _repair_dirty(session_factory, at: datetime, *, max_dirty_buckets: int,
                        max_repair_seconds: float, bucket_timeout_s: float) -> dict:
    started = time.monotonic()
    repaired = failed = 0
    queue: deque[tuple[str, str]] = deque()
    if max_dirty_buckets and max_repair_seconds > 0:
        async with session_factory() as db:
            queue = await _due(db, at, max_dirty_buckets)
    # One slice per day in turn, so a day of any size leaves the others their share of the run. A
    # slice that has started keeps its whole timeout: one cut by the end of the run is no failure.
    while queue and time.monotonic() - started < max_repair_seconds:
        endpoint_id, day = queue.popleft()
        try:
            async with asyncio.timeout(bucket_timeout_s):
                done = await _repair_slice(session_factory, endpoint_id, day, at)
        except (TimeoutError, DBAPIError):
            failed += 1
            # Only the failed slice rolled back. The marker keeps its age, its saved scan and any
            # newer revision.
            async with session_factory() as db:
                failures, retry_at = await catalog_stat_dirty.defer(db, endpoint_id, day, at)
                await db.commit()
            stuck = failures >= STUCK_AFTER_FAILURES
            log.log(logging.ERROR if stuck else logging.WARNING,
                    "catalog day repair %s: endpoint=%s day=%s failures=%d retry_at=%s",
                    "stuck" if stuck else "deferred", endpoint_id, day, failures,
                    retry_at.isoformat(timespec="seconds"), exc_info=True)
            continue
        if done is False:
            queue.append((endpoint_id, day))
        repaired += done is True
    async with session_factory() as db:
        pending, stuck, oldest = (await db.execute(select(
            func.count(), func.count().filter(EndpointStatDirty.failures >= STUCK_AFTER_FAILURES),
            func.min(EndpointStatDirty.queued_at),
        ).where(EndpointStatDirty.day >= stats.window_days(at)))).one()
    return {"repaired": repaired, "repair_failed": failed, "repair_pending": pending,
            "repair_stuck": stuck,
            "repair_oldest_s": max(0, int((at - oldest).total_seconds())) if oldest else 0}


async def _first_id_at(db: AsyncSession, since: datetime) -> int:
    """The smallest `callrecord.id` whose `created_at` is at or after `since`, by bisection on the
    primary key (ids are handed out in insert order, which is time order to within the lag). About
    twenty-five primary-key lookups instead of a table walk. Gaps in the sequence are stepped over
    with a bounded `id >= mid` probe."""
    top = (await db.execute(select(func.max(CallRecord.id)))).scalar_one()
    if top is None:
        return 1
    lo, hi = 1, int(top) + 1    # every id below `lo` is older than `since`; `hi` is past the end
    best = int(top) + 1         # the smallest id seen so far that is inside the window
    while lo < hi:
        mid = (lo + hi) // 2
        probe = (await db.execute(
            select(CallRecord.id, CallRecord.created_at).where(CallRecord.id >= mid)
            .order_by(CallRecord.id).limit(1))).first()
        if probe is None:       # nothing at or above mid
            hi = mid
            continue
        row_id, created_at = int(probe[0]), probe[1]
        if created_at >= since:
            # `row_id` is inside the window and nothing exists in [mid, row_id), so the answer is
            # either below `mid` or exactly `row_id`.
            best = min(best, row_id)
            hi = mid
        else:
            lo = row_id + 1
    return best


async def refresh(session_factory=session_maker, *, max_rows: int = 500_000,
                  batch_rows: int = BATCH_ROWS, now: datetime | None = None,
                  max_dirty_buckets: int = MAX_DIRTY_BUCKETS,
                  max_repair_seconds: float = MAX_REPAIR_SECONDS,
                  bucket_timeout_s: float = BUCKET_TIMEOUT_S) -> dict:
    """One append pass followed by bounded late-terminal repairs.

    Each batch is its own short transaction: lock the cursor row, read the next `batch_rows` audit
    rows by id, read the current value of every day bucket they touch, fold, upsert those buckets,
    advance the cursor, commit. Nothing about a bucket is carried from one batch to the next: the
    row lock serializes overlapping runs (a slow backfill still running when the next schedule
    fires), and a bucket value remembered from an earlier batch would be stale by the time the lock
    is held again, so the later upsert would erase what the other run folded in between, with the
    cursor already past those rows and nothing to recover them from.

    Corrections seed legacy mutable buckets and replace marked days after the append pass.
    Their count, elapsed-time and per-slice budgets do not bound append folding or queue
    maintenance; `max_repair_seconds` is when the last slice may start. Readers require reconciled terminal evidence before publishing async summaries.
    """
    if max_dirty_buckets < 0 or max_repair_seconds < 0 or bucket_timeout_s <= 0:
        raise ValueError("catalog repair budgets must be nonnegative, with a positive bucket timeout")
    at = now or utcnow_naive()
    young = at - LAG
    since = at - timedelta(days=stats.WINDOW_DAYS)
    consumed = 0
    buckets_touched: set[tuple[str, str]] = set()
    caught_up = False
    cursor_id, watermark = 0, None
    while consumed < max_rows and not caught_up:
        async with session_factory() as db:
            state = (await db.execute(
                select(EndpointStatCursor).where(EndpointStatCursor.id == CURSOR_ID)
                .with_for_update())).scalar_one_or_none()
            if state is None:
                state = EndpointStatCursor(id=CURSOR_ID, cursor_id=await _first_id_at(db, since) - 1)
                db.add(state)
                await db.execute(delete(RoutedCostDay))
                await db.execute(delete(EndpointRefusalHour))
            limit = min(batch_rows, max_rows - consumed)
            rows = (await db.execute(
                select(CallRecord.id, CallRecord.endpoint_id, CallRecord.status_code,
                       CallRecord.created_at, CallRecord.duration_ms, CallRecord.hit,
                       CallRecord.cost_observed_micro, CallRecord.refused_by, CallRecord.verdict,
                       CallRecord.outcome, CallRecord.org_id, CallRecord.route_cost_hit,
                       CallRecord.cost_charged_micro, CallRecord.credential_tier, CallRecord.kind,
                       CallRecord.call_ref, CallRecord.routed_fallback)
                .where(CallRecord.id > state.cursor_id).order_by(CallRecord.id).limit(limit)
            )).all()
            touched: dict[tuple[str, str], stats.Tally] = {}   # this batch only, read under the lock
            costs: dict[tuple[str, str, int], list[int]] = {}
            refused: dict[tuple[str, str, int, int], int] = {}
            reconciled: dict[tuple[str, str], bool] = {}
            batch_touched: set[tuple[str, str]] = set()
            last: tuple[int, datetime] | None = None
            deferred = False
            for (row_id, endpoint_id, status_code, created_at, duration_ms, hit, cost, refused_by, verdict,
                 outcome, org_id, cost_hit, charged, tier, kind, call_ref, routed_fallback) in rows:
                if created_at >= young:
                    deferred = True     # still inside the commit lag: this row and everything after it wait
                    break
                last = (int(row_id), created_at)
                consumed += 1
                if not endpoint_id or created_at < since:
                    continue            # a plain tool call, or older than the window (the first run's bisect edge)
                key = (endpoint_id, _day(created_at))
                if cost_hit is not None and org_id is not None and not call_events_app.is_eval(org_id):
                    c = costs.setdefault((*key, org_id), [0, 0, 0])
                    c[0], c[1], c[2] = c[0] + 1, c[1] + int(cost_hit), c[2] + int(charged or 0)
                if org_id is not None and stats.refused_by_provider(
                        status_code=status_code, credential_tier=tier, refused_by=refused_by,
                        outcome=outcome, kind=kind) and not _is_utility(endpoint_id):
                    team_hour = (*key, created_at.hour, org_id)
                    refused[team_hour] = refused.get(team_hour, 0) + 1
                tally = touched.get(key)
                if tally is None:
                    existing = await db.get(EndpointDayStat, key)
                    tally = _tally_of(existing) if existing is not None else stats.Tally()
                    touched[key] = tally
                    reconciled[key] = existing is None or existing.terminal_reconciled
                if tally.fold(status_code=status_code, created_at=created_at, duration_ms=duration_ms,
                              hit=hit, cost_observed_micro=cost, refused_by=refused_by,
                              verdict=verdict, empty_fails=catalog_store.empty_is_failure(endpoint_id),
                              outcome=outcome, hit_from=results.hit_source(endpoint_id),
                              call_ref=call_ref, routed_fallback=routed_fallback):
                    batch_touched.add(key)
            buckets_touched |= batch_touched
            for endpoint_id, day in sorted(batch_touched):
                t = touched[(endpoint_id, day)]
                await _store_tally(db, endpoint_id, day, t, at,
                                   terminal_reconciled=reconciled[(endpoint_id, day)])
            await _add_costs(db, costs)
            live = await _lock_teams(db, {k[-1] for k in costs} | {k[-1] for k in refused})
            refused = {k: n for k, n in refused.items() if k[-1] in live}
            await _add_refusals(db, refused)
            await _store_refusals(db, {k[:2] for k in refused})
            if last is not None:
                state.cursor_id, state.watermark = last
            caught_up = deferred or len(rows) < limit
            if caught_up:
                state.caught_up_at = at
            state.updated_at = at
            db.add(state)
            cursor_id, watermark = state.cursor_id, state.watermark
            await db.commit()
            if not rows:
                break
    if caught_up:
        await prune(session_factory, at, watermark)
    await _seed_corrections(session_factory, at)
    repairs = await _repair_dirty(session_factory, at, max_dirty_buckets=max_dirty_buckets,
                                 max_repair_seconds=max_repair_seconds,
                                 bucket_timeout_s=bucket_timeout_s)
    return {"rows": consumed, "buckets": len(buckets_touched), "caught_up": caught_up,
            "cursor": cursor_id, **repairs}
