"""Count the days of `EndpointDayStat` in an operator's ClickHouse (`TREG_CATALOG_STATS_SOURCE`).

`callrecord` there is the copy that old calls are read from (docs/context/architecture/old-calls.md).
A run counts whole UTC days again and replaces what is stored, so it needs no position to continue
from, no marks for late results and no repair. The rules stay in `domain.catalog.stats`: ClickHouse
groups the calls that are alike in all that decides, and `Tally.count` judges each group.

- `clickhouse`: only this counts. `endpointstatcursor` still says up to which id calls are counted, so
  that the fold of `catalog_stats` continues from there when the setting goes back.
- `compare`: the fold counts as always, and this prints where a day that is over differs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import select

from . import catalog_stats
from . import call_events as call_events_app
from ..config import get_settings
from ..domain.catalog import results, stats
from ..domain.catalog import store as catalog_store
from ..infra import catalog_stat_dirty, clickhouse
from ..infra.catalog_observations import STALE_AFTER_S
from ..infra.db import session_maker
from ..models import EndpointStatCursor
from ..timeutil import utcnow_naive
from .catalog_stats import DayCounts, _day

SLICE = timedelta(hours=12)   # of a day that one query reads. A smaller one reads nearly as much: calls are stored by team
QUERY_S = 10
TRIES = 3
RETRY_S = 2.0
MAX_ROWS = 500_000
SETTLED = timedelta(minutes=15)   # after this a call has all its neighbours: a copy is made every few minutes
# A copy may take results that came late only once a night. By this hour (UTC) it has, and the last
# RECOUNT_DAYS days are counted once more.
RECOUNT_HOUR = 10
RECOUNT_DAYS = 7
log = logging.getLogger("treg.catalog")

_IN_SLICE = ("created_at >= {since:DateTime64(6, 'UTC')} AND created_at < {until:DateTime64(6, 'UTC')} "
             "AND id <= {upto:Int64} AND endpoint_id != ''")
_CALLS = f"""SELECT endpoint_id, status_code, hit, outcome, verdict, sign(cost_observed_micro) AS cost,
    count(), max(created_at), count(duration_ms), groupArraySample({stats.LATENCY_SAMPLE})(duration_ms)
FROM callrecord FINAL WHERE {_IN_SLICE} AND refused_by IS NULL
GROUP BY endpoint_id, status_code, hit, outcome, verdict, cost"""
_COSTS = f"""SELECT endpoint_id, org_id, count(), sum(route_cost_hit), sum(ifNull(cost_charged_micro, 0))
FROM callrecord FINAL WHERE {_IN_SLICE} AND route_cost_hit IS NOT NULL AND org_id != 0
GROUP BY endpoint_id, org_id"""
_REFUSALS = f"""SELECT endpoint_id, toHour(created_at) AS hour, org_id, status_code, credential_tier, refused_by,
    outcome, kind, count()
FROM callrecord FINAL WHERE {_IN_SLICE} AND status_code = 429 AND org_id != 0
GROUP BY endpoint_id, hour, org_id, status_code, credential_tier, refused_by, outcome, kind"""


async def run(session_factory=session_maker, *, now: datetime | None = None, **budgets) -> dict:
    """One pass of `treg-worker catalog stats`, from the source the settings name."""
    source = get_settings().catalog_stats_source
    if source == "clickhouse":
        return await refresh(session_factory, now=now)
    if source == "postgres":
        return await catalog_stats.refresh(session_factory, now=now, **budgets)
    before = await _state(session_factory)
    result = await catalog_stats.refresh(session_factory, now=now, **budgets)
    return {**result, "compare": await compare(session_factory, before, now=now)}


async def _state(session_factory) -> EndpointStatCursor | None:
    async with session_factory() as db:
        return await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID)


async def _query(sql: str, params: dict) -> list[list]:
    """An answer, tried again a few times: customers' reads can hold every place for a moment."""
    for left in reversed(range(TRIES)):
        try:
            return await clickhouse.query(sql, params, max_rows=MAX_ROWS, timeout_s=QUERY_S, limit_s=QUERY_S)
        except clickhouse.ClickHouseUnavailable:
            if not left:
                raise
            await asyncio.sleep(RETRY_S)
    raise AssertionError("unreachable")


_NEWEST = ("SELECT count(), max(id), max(created_at) FROM callrecord WHERE "
           "created_at >= {since:DateTime64(6, 'UTC')} AND created_at < {until:DateTime64(6, 'UTC')}")


async def _newest(since: datetime, until: datetime) -> tuple[int, datetime] | None:
    """The highest id and the latest time of the calls made in between."""
    [[calls, call_id, made]] = await _query(_NEWEST, {"since": since, "until": until})
    return (int(call_id), datetime.fromisoformat(made)) if calls else None


async def position(at: datetime) -> tuple[tuple[int, datetime], datetime]:
    """The highest id to count with the time of its newest call, and the time of the copy's newest
    call. Calls of the last `LAG` before that one wait for the next run, unless it is `SETTLED`: some
    beside them may still be on their way."""
    newest = await _newest(at - timedelta(seconds=STALE_AFTER_S), at)
    if newest is None:
        raise clickhouse.ClickHouseUnavailable("no recent call: the copy stands still")
    if newest[1] <= at - SETTLED:
        return newest, newest[1]
    return await _newest(newest[1] - timedelta(days=1), newest[1] - catalog_stats.LAG) or newest, newest[1]


async def read_day(day: datetime, upto: int, at: datetime) -> DayCounts:
    """One UTC day, counted as far as it has come `at` that moment."""
    cat = catalog_store.load()
    counts = DayCounts()
    samples: dict[str, list[tuple[int, list[int]]]] = {}
    costs: dict[tuple[str, int], list[int]] = {}
    refused: dict[str, dict[tuple[int, int], int]] = {}
    since = day
    while since < min(day + timedelta(days=1), at):
        params = {"since": since, "until": since + SLICE, "upto": upto}
        for endpoint_id, status, hit, outcome, verdict, cost, calls, last, timed, sample in await _query(_CALLS, params):
            tally = counts.tallies.setdefault(endpoint_id, stats.Tally())
            success = tally.count(calls, last=datetime.fromisoformat(last), status_code=status, hit=None if hit is None else bool(hit),
                                  cost_observed_micro=cost, verdict=verdict, outcome=outcome,
                                  empty_fails=catalog_store.empty_is_failure(endpoint_id),
                                  hit_from=results.hit_source(endpoint_id))
            if success and timed:
                tally.latency_seen += timed
                samples.setdefault(endpoint_id, []).append((timed, sample))
        for endpoint_id, org_id, calls, hits, charged in await _query(_COSTS, params):
            if not call_events_app.is_eval(org_id):
                total = costs.setdefault((endpoint_id, org_id), [0, 0, 0])
                total[:] = total[0] + calls, total[1] + hits, total[2] + charged
        for endpoint_id, hour, org_id, status, tier, refused_by, outcome, kind, calls in await _query(_REFUSALS, params):
            if stats.refused_by_provider(status_code=status, credential_tier=tier, refused_by=refused_by,
                                         outcome=outcome, kind=kind) \
                    and (cat.by_id.get(cat.id_of(endpoint_id)) or {}).get("kind") != "utility":
                hours = refused.setdefault(endpoint_id, {})
                hours[hour, org_id] = hours.get((hour, org_id), 0) + calls
        since += SLICE
    for endpoint_id, parts in samples.items():
        counts.tallies[endpoint_id].latencies = stats.joint_sample(parts)
    counts.costs = {key: tuple(total) for key, total in costs.items()}
    counts.refusals = {endpoint_id: (sum(min(n, stats.REFUSAL_HOUR_CAP) for n in hours.values()),
                                     len({org_id for _, org_id in hours}))
                       for endpoint_id, hours in refused.items()}
    return counts


def due(before: EndpointStatCursor | None, at: datetime, marked: Iterable[str] = ()) -> list[datetime]:
    """The days to count, in order.

    First every day from the one the last run got to, so that the position never passes a day that is
    not counted to its end; with nothing stored that is the whole window. Then today. Then those that
    can wait, so that one that fails does not hold up today: yesterday once an hour, and with every
    run of a day's first hour, because it still gets its last calls; the last `RECOUNT_DAYS` once a day after
    `RECOUNT_HOUR`; and the `marked` ones. The oldest of them first: tomorrow it is not among them."""
    today = at.replace(hour=0, minute=0, second=0, microsecond=0)
    first = today - timedelta(days=stats.WINDOW_DAYS)
    if before is None or before.watermark is None:
        reached, again = first, 0
    else:
        reached = max(first, datetime.combine(before.watermark.date(), datetime.min.time()))
        again = RECOUNT_DAYS if before.updated_at < today + timedelta(hours=RECOUNT_HOUR) <= at else int(
            at.hour == 0 or before.updated_at < at.replace(minute=0, second=0, microsecond=0))
    needed = [reached + timedelta(days=n) for n in range((today - reached).days)] + [today]
    rest = {today - timedelta(days=n) for n in range(1, again + 1)} | {
        day for day in map(datetime.fromisoformat, marked) if first <= day < today}
    return needed + sorted(rest - set(needed))


async def refresh(session_factory=session_maker, *, now: datetime | None = None) -> dict:
    """Count the days that are due and replace them, each in its own transaction with the position it
    was counted to, so a run that stops leaves a state both sources go on from."""
    at = now or utcnow_naive()
    before = await _state(session_factory)
    async with session_factory() as db:
        # Half the time that readers wait for a correction: until then the usual turn of its day does.
        marked = await catalog_stat_dirty.marked_days(db, at - timedelta(seconds=STALE_AFTER_S / 2))
    newest, copied_at = await position(at)
    calls = written = 0
    refused = []
    today, passed = _day(at), False
    days = due(before, at, marked)
    for day in days:
        name = _day(day)
        reached = newest
        if not passed and name != today:
            end = await _newest(day, day + timedelta(days=1))
            reached = min(newest, end) if end else None
        counts = await read_day(day, newest[0], at)
        async with session_factory() as db:
            state = (await db.execute(select(EndpointStatCursor).where(
                EndpointStatCursor.id == catalog_stats.CURSOR_ID).with_for_update())).scalar_one_or_none()
            if state is not None and state.cursor_id > newest[0]:
                # Another run counted further, or the copy is still behind the fold it takes over from.
                return {"source": "clickhouse", "caught_up": False, "cursor": state.cursor_id, "behind": True}
            if not counts.tallies and await catalog_stats.stored_calls(db, name):
                # Where this database has none of its calls either, their teams were deleted, and what was
                # still to be corrected with them. Else the copy lacks the day, and the position must not pass it.
                if not await catalog_stats.has_calls(db, day, newest[0]):
                    await catalog_stat_dirty.clear(db, name, at)
                elif not passed:
                    raise clickhouse.ClickHouseUnavailable(f"the copy has no call of {name}, and the database has")
                log.error("catalog day %s has no call in ClickHouse: what is stored is kept", name)
                refused.append(name)
            else:
                written += await catalog_stats.replace_day(db, name, counts, at)
                await catalog_stat_dirty.clear(db, name, at)
            if not passed:
                if state is None:
                    state = EndpointStatCursor(id=catalog_stats.CURSOR_ID, updated_at=at)
                if reached and reached[0] >= state.cursor_id:
                    state.cursor_id, state.watermark = reached
                if name == today:
                    # Of the copy and not of this run: a copy that stands still ages like a fold that stopped.
                    state.caught_up_at, state.updated_at, passed = copied_at, at, True
                db.add(state)
            await db.commit()
        calls += counts.calls
    await catalog_stats.prune(session_factory, at, newest[1])
    return {"source": "clickhouse", "days": len(days), "calls": calls, "buckets": written, "caught_up": True,
            "cursor": newest[0], **({"refused": refused} if refused else {})}


async def compare(session_factory, before: EndpointStatCursor | None, *, now: datetime | None = None) -> dict:
    """How the days that are due and over differ from what the fold stored. It never fails the run."""
    at = now or utcnow_naive()
    state = await _state(session_factory)
    if before is None or state is None or state.watermark is None:
        return {"skipped": "nothing is stored yet"}
    out: dict = {}
    try:
        (upto, watermark), _ = await position(at)
        for day in due(before, at):
            if day.date() >= min(watermark, state.watermark).date():
                continue   # one of the two still counts it
            started = time.monotonic()
            counts = await read_day(day, upto, at)
            async with session_factory() as db:
                stored = await catalog_stats.stored_day(db, _day(day))
            out[_day(day)] = {**difference(stored, counts), "seconds": round(time.monotonic() - started, 1)}
    except clickhouse.ClickHouseUnavailable as exc:
        out["failed"] = str(exc)
    return out


def difference(stored: DayCounts, counted: DayCounts) -> dict:
    """What a person needs to judge a day: calls on both sides, by how much each number differs over
    all endpoints, and the endpoint whose success rate moves most."""
    out: dict = {"calls": [stored.calls, counted.calls]}
    ids = stored.tallies.keys() | counted.tallies.keys()
    none = stats.Tally()
    for name in ("n", "ok", "bad", "hits", "hit_decided", "paid_hits", "free_misses", "latency_seen"):
        gaps = [abs(getattr(counted.tallies.get(i, none), name) - getattr(stored.tallies.get(i, none), name))
                for i in ids]
        if any(gaps):
            out[name] = {"endpoints": sum(map(bool, gaps)), "calls": sum(gaps)}
    if verdicts := sum(stored.tallies.get(i, none).verdicts != counted.tallies.get(i, none).verdicts for i in ids):
        out["verdicts"] = {"endpoints": verdicts}
    for name in ("refusals", "costs"):
        a, b = getattr(stored, name), getattr(counted, name)
        if rows := sum(a.get(key) != b.get(key) for key in a.keys() | b.keys()):
            out[name] = {"rows": rows}

    def rate(tally: stats.Tally | None) -> float | None:
        decided = tally.ok + tally.bad if tally else 0
        return tally.ok / decided if decided >= stats.MIN_SAMPLES else None
    moves = [(abs(a - b), i) for i in ids
             if (a := rate(stored.tallies.get(i))) is not None and (b := rate(counted.tallies.get(i))) is not None]
    move, endpoint_id = max(moves, default=(0, ""))
    if move:
        out["largest_ok_rate_move"] = {"endpoint": endpoint_id, "by": round(move, 4)}
    return out
