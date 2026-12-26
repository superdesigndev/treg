"""Process cache and Postgres adapter for Catalog endpoint observations.

Catalog reliability is an optional, lossy read model. A cold cache must never make an open Catalog
request wait for Postgres, while a search burst must never turn one slow aggregate into one checked
out connection per request. This adapter therefore serves fresh or stale endpoint entries
immediately and owns one process-level refresh task for every concurrent caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..domain.catalog import stats

FRESH_TTL_S = 5 * 60
STALE_TTL_S = 30 * 60
REFRESH_RETRY_S = 60
# The folded read model is trusted only while its worker keeps running. Generous against a cron
# scheduled every few minutes, so a slow backfill or one failed run does not discard the read
# model; an unavailable worker must never send optional observations back to the audit table.
STALE_AFTER_S = 2 * 3600

log = logging.getLogger("treg.catalog")


@dataclass(frozen=True)
class EndpointObservationCacheCounts:
    """Entry-level cache counters plus refresh attempts and failures."""

    fresh: int
    stale: int
    miss: int
    refresh: int
    refresh_failure: int


@dataclass(frozen=True)
class _Entry:
    value: dict | None   # None: read, and nothing to publish (never called)
    stored_at: float


class EndpointObservationUnavailable(Exception):
    """Some requested observations have no trustworthy fold; completed ones may still be cached.

    Missing evidence is different from an endpoint with zero calls. In particular, an unavailable
    endpoint must not renew an old cache entry's lifetime while its worker is behind.
    """

    def __init__(self, completed: stats.ObservationSnapshot | None = None) -> None:
        super().__init__("catalog observation fold unavailable")
        self.completed = completed if completed is not None else {}


class PostgresEndpointObservationReader:
    """Read only the worker's bounded day buckets, including reconciled async terminal evidence.

    The cursor must have caught up recently. Async endpoints with result adapters additionally
    require reconciled buckets and no terminal correction overdue for more than `STALE_AFTER_S`.
    Unavailable observations are omitted through a partial-result exception; no request-triggered
    refresh ever falls back to scanning `CallRecord`.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_many(self, endpoint_ids: Collection[str]) -> stats.ObservationSnapshot:
        ids = list(dict.fromkeys(endpoint_ids))
        if not ids:
            return {}
        from ..domain.catalog import store as catalog_store  # the per-success set is a catalog fact, read at query time
        from ..models import EndpointDayStat, EndpointStatDirty
        from ..timeutil import utcnow_naive
        cat = catalog_store.load()
        async_ids = {i for i in ids if (cat.by_id.get(i) or {}).get("async")}
        # Adapter presence matters even after verification is lost: already-recorded terminal
        # evidence must still be reconciled before these buckets can be published.
        mutable_async_ids = {i for i in ids if i in async_ids and i in cat.adapters}
        # Async per-success endpoints use the terminal verdict exclusively. A completed
        # hit can report zero credits, so charge-based miss inference would skew routing.
        per_success = {i for i in ids if i not in async_ids
                       and ((cat.by_id.get(i) or {}).get("cost") or {}).get("type") == "per_success"}
        since = {i: str((cat.by_id.get(i) or {}).get("observed_from") or "") for i in ids}
        window = stats.window_days()
        cutoff = utcnow_naive() - timedelta(seconds=STALE_AFTER_S)
        async with self._session_factory() as db:
            if db.get_bind().dialect.name == "postgresql":
                # Keep cursor, buckets and correction age in one short read-only snapshot. A
                # repair committing between these reads must not make an older bucket look clean.
                await db.connection(execution_options={
                    "isolation_level": "REPEATABLE READ", "postgresql_readonly": True,
                })
            await _require_current_fold(db, cutoff)
            # Cast in SQL: asyncpg decodes a json column on the event loop, before SQLAlchemy.
            rows = (await db.execute(
                select(EndpointDayStat.endpoint_id, EndpointDayStat.day, EndpointDayStat.n,
                       EndpointDayStat.ok, EndpointDayStat.bad, EndpointDayStat.last_ok_at,
                       EndpointDayStat.fallback_ok, EndpointDayStat.fallback_bad,
                       EndpointDayStat.hits, EndpointDayStat.hit_decided, EndpointDayStat.paid_hits,
                       EndpointDayStat.free_misses, EndpointDayStat.latency_seen,
                       EndpointDayStat.terminal_reconciled,
                       cast(EndpointDayStat.latency_sample, Text).label("latency_sample"))
                .where(EndpointDayStat.endpoint_id.in_(cat.recorded_as(ids)), EndpointDayStat.day >= window))).all()
            overdue = (await db.execute(
                select(EndpointStatDirty.endpoint_id, EndpointStatDirty.day).where(
                    EndpointStatDirty.endpoint_id.in_(cat.recorded_as(mutable_async_ids)),
                    EndpointStatDirty.day >= window, EndpointStatDirty.queued_at < cutoff)
            )).all() if mutable_async_ids else []
        # `observed_from` on an entry drops the days before it: the provider replaced the service,
        # and those calls measured the old one.
        folded = [(cat.id_of(row.endpoint_id), row) for row in rows]
        folded = [(endpoint_id, row) for endpoint_id, row in folded if row.day >= since.get(endpoint_id, "")]
        unavailable = {endpoint_id for endpoint_id, row in folded
                       if endpoint_id in mutable_async_ids and not row.terminal_reconciled}
        late = [(cat.id_of(recorded), day) for recorded, day in overdue]
        unavailable.update(endpoint_id for endpoint_id, day in late if day >= since[endpoint_id])
        folded = [(endpoint_id, row) for endpoint_id, row in folded if endpoint_id not in unavailable]
        # A full window is millions of samples: on the loop it stalls every request in the process.
        completed = await asyncio.to_thread(
            _publish, [i for i in ids if i not in unavailable], folded, per_success)
        if unavailable:
            raise EndpointObservationUnavailable(completed)
        return completed

    def peek_many(self, endpoint_ids: Collection[str]) -> stats.ObservationSnapshot:
        return {}

    def pending(self, endpoint_ids: Collection[str]) -> bool:
        return False   # every read waits on the database, so nothing is ever still on its way

    async def routed_costs(self, endpoint_ids: Collection[str]) -> stats.RoutedCostSnapshot:
        ids = list(dict.fromkeys(endpoint_ids))
        if not ids:
            return {}
        from ..models import RoutedCostDay
        from ..timeutil import utcnow_naive
        cutoff = utcnow_naive() - timedelta(seconds=STALE_AFTER_S)
        async with self._session_factory() as db:
            if db.get_bind().dialect.name == "postgresql":
                await db.connection(execution_options={
                    "isolation_level": "REPEATABLE READ", "postgresql_readonly": True,
                })
            await _require_current_fold(db, cutoff)
            rows = (await db.execute(
                select(RoutedCostDay.endpoint_id, RoutedCostDay.day, RoutedCostDay.org_id,
                       RoutedCostDay.calls, RoutedCostDay.hits, RoutedCostDay.charged_micro)
                .where(RoutedCostDay.endpoint_id.in_(ids),
                       RoutedCostDay.day >= stats.window_days(days=max(stats.COST_WINDOWS))))).all()
        return stats.routed_costs(stats.CostDay(*row) for row in rows)


async def _require_current_fold(db: AsyncSession, cutoff) -> None:
    """Raise `EndpointObservationUnavailable` unless the worker's fold caught up recently."""
    from ..models import EndpointStatCursor
    # Only the two times it judges: behind a transaction pooler the server keeps one prepared
    # statement per query text, and a column whose type changes under it (`cursor_id`, widened by
    # alembic 0164) would fail every later read.
    cursor = (await db.execute(
        select(EndpointStatCursor.caught_up_at, EndpointStatCursor.updated_at)
        .where(EndpointStatCursor.id == "callrecord"))).one_or_none()
    if (cursor is None or cursor.caught_up_at is None
            or cursor.updated_at < cutoff or cursor.caught_up_at < cutoff):
        raise EndpointObservationUnavailable()


def _publish(ids: list[str], folded: list[tuple], per_success: set[str]) -> stats.ObservationSnapshot:
    """One endpoint at a time, so only that endpoint's samples are decoded at once."""
    from ..timeutil import utcnow_naive
    days: dict[str, list] = {}
    for endpoint_id, row in folded:
        days.setdefault(endpoint_id, []).append(row)
    now = utcnow_naive()
    out: stats.ObservationSnapshot = {}
    for endpoint_id in ids:
        out.update(stats.publish([endpoint_id], stats.merged((endpoint_id, stats.Tally(
            n=row.n, ok=row.ok, bad=row.bad, fallback_ok=row.fallback_ok,
            fallback_bad=row.fallback_bad, last_ok=row.last_ok_at, hits=row.hits,
            hit_decided=row.hit_decided, paid_hits=row.paid_hits, free_misses=row.free_misses,
            latency_seen=row.latency_seen, latencies=_samples(row.latency_sample),
        )) for row in days.get(endpoint_id, ())), per_success=per_success, now=now))
    return out


def _samples(value) -> list[int]:
    if isinstance(value, (str, bytes)):
        value = json.loads(value)
    return list(value or [])


class _SnapshotCache:
    """Endpoint-level stale-while-revalidate cache with process-level singleflight.

    Reads never await the source. A fresh entry is at most five minutes old; an entry between five
    and thirty minutes old is returned while refresh runs; a missing or older entry is omitted until
    refresh succeeds. One shared task batches concurrent misses, and endpoint ids already in flight
    are not queued a second time.
    """

    def __init__(
        self,
        fetch: Callable[[tuple[str, ...]], Awaitable[dict]],
        *,
        name: str,
        clock: Callable[[], float] = time.monotonic,
        fresh_ttl_s: float = FRESH_TTL_S,
        stale_ttl_s: float = STALE_TTL_S,
        retry_s: float = REFRESH_RETRY_S,
    ) -> None:
        if fresh_ttl_s < 0 or stale_ttl_s < fresh_ttl_s:
            raise ValueError("cache TTLs must satisfy 0 <= fresh <= stale")
        self._fetch = fetch
        self._name = name
        self._clock = clock
        self._fresh_ttl_s = fresh_ttl_s
        self._stale_ttl_s = stale_ttl_s
        self._retry_s = max(REFRESH_RETRY_S, retry_s)
        self._entries: dict[str, _Entry] = {}
        self._pending: set[str] = set()
        self._inflight: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._retry_not_before = 0.0
        self._fresh = 0
        self._stale = 0
        self._miss = 0
        self._refresh = 0
        self._refresh_failure = 0

    @property
    def counts(self) -> EndpointObservationCacheCounts:
        return EndpointObservationCacheCounts(
            fresh=self._fresh,
            stale=self._stale,
            miss=self._miss,
            refresh=self._refresh,
            refresh_failure=self._refresh_failure,
        )

    def peek_many(self, endpoint_ids: Collection[str]) -> stats.ObservationSnapshot:
        now = self._clock()
        return {
            endpoint_id: entry.value
            for endpoint_id in endpoint_ids
            if (entry := self._entries.get(endpoint_id)) is not None
            and entry.value is not None and now - entry.stored_at <= self._stale_ttl_s
        }

    async def get_many(self, endpoint_ids: Collection[str]) -> stats.ObservationSnapshot:
        ids = [endpoint_id for endpoint_id in dict.fromkeys(endpoint_ids) if endpoint_id]
        if not ids:
            return {}

        now = self._clock()
        result: stats.ObservationSnapshot = {}
        refresh_ids: set[str] = set()
        async with self._lock:
            for endpoint_id in ids:
                entry = self._entries.get(endpoint_id)
                age = now - entry.stored_at if entry is not None else None
                if entry is not None and age is not None and age <= self._fresh_ttl_s:
                    self._fresh += 1
                    if entry.value is not None:
                        result[endpoint_id] = entry.value
                elif entry is not None and age is not None and age <= self._stale_ttl_s:
                    self._stale += 1
                    if entry.value is not None:
                        result[endpoint_id] = entry.value
                    refresh_ids.add(endpoint_id)
                else:
                    self._miss += 1
                    refresh_ids.add(endpoint_id)
                    if entry is not None:
                        del self._entries[endpoint_id]

            if not self._closed and refresh_ids:
                self._pending.update(refresh_ids - self._inflight)
                self._start_refresh_locked(now)
        return result

    def _start_refresh_locked(self, now: float) -> None:
        if (self._task is None and self._pending and now >= self._retry_not_before
                and not self._closed):
            self._task = asyncio.create_task(
                self._refresh_loop(), name=self._name
            )

    async def _refresh_loop(self) -> None:
        try:
            while True:
                async with self._lock:
                    if (self._closed or not self._pending
                            or self._clock() < self._retry_not_before):
                        return
                    endpoint_ids = tuple(sorted(self._pending))
                    self._pending.clear()
                    self._inflight.update(endpoint_ids)
                    self._refresh += 1

                try:
                    failed = False
                    try:
                        refreshed = await self._fetch(endpoint_ids)
                    except asyncio.CancelledError:
                        raise
                    except EndpointObservationUnavailable as exc:
                        refreshed = exc.completed
                        failed = True
                        log.warning("endpoint stats fold unavailable")
                    except Exception:
                        refreshed = {}
                        failed = True
                        log.warning("endpoint stats refresh unavailable", exc_info=True)
                    stored_at = self._clock()
                    async with self._lock:
                        # A successful empty result may be cached, but an unavailable fold must
                        # leave any old entry and its original expiry untouched.
                        for endpoint_id in endpoint_ids:
                            if endpoint_id in self._inflight and (not failed or endpoint_id in refreshed):
                                self._entries[endpoint_id] = _Entry(value=refreshed.get(endpoint_id),
                                                                    stored_at=stored_at)
                        if failed:
                            self._refresh_failure += 1
                            self._retry_not_before = stored_at + self._retry_s
                        else:
                            self._retry_not_before = 0.0
                finally:
                    async with self._lock:
                        self._inflight.difference_update(endpoint_ids)
        finally:
            async with self._lock:
                if self._task is asyncio.current_task():
                    self._task = None

    def pending(self, endpoint_ids: Collection[str]) -> bool:
        """Whether any of these has never been read and is being read now: a view that shows it
        unmeasured may have numbers a moment later."""
        return any(i not in self._entries and (i in self._pending or i in self._inflight) for i in endpoint_ids)

    async def wait_for_idle(self) -> None:
        """Wait for the current shared refresh task, primarily for orderly tests and shutdown."""
        async with self._lock:
            task = self._task
        if task is not None:
            await asyncio.shield(task)

    async def reset(self) -> None:
        """Clear process state, used when an owning database is reset in tests."""
        await self._cancel_task(close=False)
        async with self._lock:
            self._entries.clear()
            self._pending.clear()
            self._inflight.clear()
            self._retry_not_before = 0.0
            self._fresh = self._stale = self._miss = 0
            self._refresh = self._refresh_failure = 0

    async def aclose(self) -> None:
        """Stop accepting refresh work and cancel the task owned by this app instance."""
        await self._cancel_task(close=True)

    async def _cancel_task(self, *, close: bool) -> None:
        async with self._lock:
            self._closed = close
            self._pending.clear()
            task = self._task
            if task is not None:
                task.cancel()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task


class CachedEndpointObservationReader(_SnapshotCache):
    """The observations cache, and beside it one for routed costs with the same lifetimes."""

    def __init__(self, source: stats.EndpointObservationReader, **options) -> None:
        super().__init__(lambda ids: source.get_many(ids), name="catalog-endpoint-observations-refresh", **options)
        self._source = source
        self._costs = _SnapshotCache(lambda ids: source.routed_costs(ids),
                                     name="catalog-routed-costs-refresh", **options)

    async def routed_costs(self, endpoint_ids: Collection[str]) -> stats.RoutedCostSnapshot:
        return await self._costs.get_many(endpoint_ids)

    async def wait_for_idle(self) -> None:
        await super().wait_for_idle()
        await self._costs.wait_for_idle()

    async def reset(self) -> None:
        await super().reset()
        await self._costs.reset()

    async def aclose(self) -> None:
        await super().aclose()
        await self._costs.aclose()
