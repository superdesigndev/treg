"""The folded read model behind catalog reliability: `treg-worker catalog stats`.

What these pin: that the buckets say exactly what the live aggregate says for the same rows (the
judgement calls live once, in `stats.publish`, and the fold mirrors the SQL predicates); that the
cursor never consumes a row still inside the commit lag; that the first run starts inside the
window and later runs resume; that unavailable folds never trigger request-time audit scans.
"""

from __future__ import annotations

import random
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from treg.application import catalog_stats
from treg.domain.catalog import stats
from treg.infra import catalog_observations
from treg.infra.catalog_observations import (
    CachedEndpointObservationReader, EndpointObservationUnavailable, PostgresEndpointObservationReader,
)
from treg.infra.catalog_stat_dirty import mark_dirty
from treg.infra.db import session_maker
from treg.models import CallRecord, EndpointDayStat, EndpointStatCursor

EP = "tikhub.tiktok.user.profile"
EP2 = "tomba.people.email.find"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _record(endpoint_id: str | None, status: int, ms: int | None = 100, *, ago: timedelta,
                  refused_by: str | None = None, hit: bool | None = None, cost: int | None = None,
                  verdict: str | None = None, outcome: str | None = None,
                  call_ref: str = "", routed_fallback: bool | None = None) -> int:
    async with session_maker() as db:
        row = CallRecord(org_id=1, user_email="a@b.c", tool_name=endpoint_id or "plain", method="GET",
                         path="/x", status_code=status, endpoint_id=endpoint_id, duration_ms=ms,
                         refused_by=refused_by, hit=hit, cost_observed_micro=cost, verdict=verdict,
                         outcome=outcome, call_ref=call_ref, routed_fallback=routed_fallback,
                         created_at=_now() - ago)
        db.add(row)
        await db.commit()
        return row.id


async def _live(ids, **kw):
    async with session_maker() as db:
        return await stats.observed(db, ids, **kw)


async def _cursor() -> EndpointStatCursor | None:
    async with session_maker() as db:
        return await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID)


async def test_buckets_publish_exactly_what_the_live_aggregate_publishes(clients):
    """Same rows, same numbers: every rule the live query encodes in SQL, the fold encodes in
    Python, and `publish` is shared. A drift here is a catalog that changes its mind about a
    provider depending on which path answered."""
    old = timedelta(days=3)
    for i in range(8):
        await _record(EP, 200, 100 + i * 10, ago=old, hit=True)
    for _ in range(2):
        await _record(EP, 500, 900, ago=old, hit=None)
    await _record(EP, 405, 50, ago=old)                       # the catalog's fault: counts as bad
    await _record(EP, 422, 50, ago=old)                       # the caller's fault: a sample, not decided
    await _record(EP, 402, None, ago=old, refused_by="balance")  # never reached the provider
    for _ in range(6):
        await _record(EP2, 200, 300, ago=timedelta(days=1), hit=None, cost=0)   # per_success: free miss
    for _ in range(3):
        await _record(EP2, 200, 200, ago=timedelta(days=1), hit=None, cost=5000)  # per_success: paid hit
    await _record(None, 200, 10, ago=old)                     # a plain tool call: not catalog evidence
    await _record(EP, 200, 5, ago=timedelta(days=31))         # outside the window

    result = await catalog_stats.refresh(session_maker, now=_now())
    assert result["caught_up"] and result["rows"] > 0

    live = await _live([EP, EP2], per_success={EP2})
    reader = PostgresEndpointObservationReader(session_maker)
    folded = await reader.get_many([EP, EP2])
    # The reader computes per_success from the catalog; EP2 is per_success there too.
    assert folded[EP] == live[EP]
    assert folded[EP]["samples"] == 12 and folded[EP]["decided"] == 11
    assert folded[EP]["ok_rate"] == round(8 / 11, 4)
    assert folded[EP]["p50_ms"] == live[EP]["p50_ms"] and folded[EP]["p95_ms"] == live[EP]["p95_ms"]
    assert folded[EP]["last_ok_days"] == 3
    assert folded[EP2]["samples"] == 9 and folded[EP2]["hit_samples"] == live[EP2]["hit_samples"]
    async with session_maker() as db:
        days = (await db.execute(select(EndpointDayStat.day).where(EndpointDayStat.endpoint_id == EP))).scalars().all()
    assert len(days) == 1       # every EP row landed on one UTC day


async def test_rows_inside_the_commit_lag_wait_for_the_next_run(clients):
    """An audit row commits a few seconds after its `created_at`. A row younger than the lag is
    not consumed, and neither is anything after it, so a slow commit can never be skipped."""
    for _ in range(6):
        await _record(EP, 200, 100, ago=timedelta(minutes=5))
    young = await _record(EP, 500, 100, ago=timedelta(seconds=5))
    result = await catalog_stats.refresh(session_maker, now=_now())
    assert result["rows"] == 6 and result["caught_up"]
    assert (await _cursor()).cursor_id == young - 1
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP]["samples"] == 6 and folded[EP]["ok_rate"] == 1.0

    later = await catalog_stats.refresh(session_maker, now=_now() + timedelta(minutes=2))
    assert later["rows"] == 1
    assert (await _cursor()).cursor_id == young
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP]["samples"] == 7 and folded[EP]["ok_rate"] == round(6 / 7, 4)


def _async_without_adapter(monkeypatch) -> str:
    from treg.domain.catalog import store as catalog_store

    endpoint = "test.async.unclassified"
    catalog = catalog_store.load()
    monkeypatch.setitem(catalog.by_id, endpoint, {
        "id": endpoint, "async": {"state": "status"}, "cost": {"type": "per_success"},
    })
    assert endpoint not in catalog.adapters
    return endpoint


async def test_async_without_adapter_publishes_complete_folded_evidence(clients, monkeypatch):
    """A task ticket does not make otherwise immutable HTTP evidence need a live scan.

    Preserve recorded hits, but never manufacture async hits or misses from paid/free calls.
    """
    endpoint = _async_without_adapter(monkeypatch)
    for n in range(20):
        await _record(endpoint, 200, 100, ago=timedelta(days=3), hit=n < 12, cost=0)
    for n in range(6):
        await _record(endpoint, 200, 300, ago=timedelta(days=1), cost=5000 if n % 2 else 0)
    for status in (500, 405, 422):
        await _record(endpoint, status, 900, ago=timedelta(days=1))
    await _record(endpoint, 402, None, ago=timedelta(days=1), refused_by="balance")
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]

    async def no_live_aggregate(*args, **kwargs):
        raise AssertionError("immutable async observations must come from their day buckets")

    monkeypatch.setattr(stats, "observed", no_live_aggregate)
    observation = (await PostgresEndpointObservationReader(session_maker).get_many([endpoint]))[endpoint]
    assert observation == {
        "samples": 29, "decided": 28, "ok_rate": round(26 / 28, 4),
        "p50_ms": 100, "p95_ms": 300, "last_ok_days": 1,
        "hit_rate": 0.6, "hit_samples": 20,
    }


async def test_async_hits_are_read_after_the_fold_cursor_passes_submission(clients, monkeypatch):
    """A mixed read sees terminal corrections after their original day bucket is reconciled.

    Losing verification later cannot erase already-recorded terminal evidence.
    """
    from treg.domain.catalog import store as catalog_store

    endpoint = "wiza.people.email.find"
    folded_endpoint = _async_without_adapter(monkeypatch)
    for _ in range(6):
        await _record(folded_endpoint, 200, 100, ago=timedelta(hours=1), cost=0)
    row_ids = [await _record(endpoint, 200, 100, ago=timedelta(hours=1), cost=0)
               for _ in range(20)]
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    async with session_maker() as db:
        bucket = (await db.execute(select(EndpointDayStat).where(
            EndpointDayStat.endpoint_id == endpoint))).scalar_one()
        assert bucket.terminal_reconciled is True

    async def no_live_aggregate(*args, **kwargs):
        raise AssertionError("terminal async evidence must be read from reconciled day buckets")

    monkeypatch.setattr(stats, "observed", no_live_aggregate)
    reader = PostgresEndpointObservationReader(session_maker)
    pending = await reader.get_many([folded_endpoint, endpoint])
    assert pending[endpoint]["hit_samples"] == 0
    assert pending[folded_endpoint]["samples"] == 6
    assert pending[folded_endpoint]["hit_samples"] == 0

    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).where(CallRecord.id.in_(row_ids)))).scalars().all()
        for n, row in enumerate(rows):
            row.hit = n < 12
            db.add(row)
        await mark_dirty(db, {(row.endpoint_id, row.created_at.strftime("%Y-%m-%d")) for row in rows})
        await db.commit()
    catalog = catalog_store.load()
    monkeypatch.setitem(catalog.adapters, endpoint,
                        replace(catalog.adapters[endpoint], verified=False, miss=""))
    repaired = await catalog_stats.refresh(session_maker, now=_now())
    assert repaired["caught_up"] and repaired["repaired"] == 1
    async with session_maker() as db:
        bucket = (await db.execute(select(EndpointDayStat).where(
            EndpointDayStat.endpoint_id == endpoint))).scalar_one()
        assert bucket.terminal_reconciled is True
        assert bucket.hit_decided == 20 and bucket.hits == 12
    final = await reader.get_many([folded_endpoint, endpoint])
    assert final[endpoint]["hit_samples"] == 20 and final[endpoint]["hit_rate"] == 0.6
    assert final[folded_endpoint] == pending[folded_endpoint]


async def test_cold_async_cache_completes_from_existing_day_buckets(clients, monkeypatch):
    endpoint = _async_without_adapter(monkeypatch)
    for _ in range(6):
        await _record(endpoint, 200, 100, ago=timedelta(hours=1), cost=0)
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]

    async def no_live_aggregate(*args, **kwargs):
        raise AssertionError("a cold cache must not re-aggregate immutable async calls")

    monkeypatch.setattr(stats, "observed", no_live_aggregate)
    reader = CachedEndpointObservationReader(PostgresEndpointObservationReader(session_maker))
    try:
        assert await reader.get_many([endpoint]) == {}
        assert reader.pending([endpoint])
        await reader.wait_for_idle()
        assert reader.counts.refresh_failure == 0
        observation = (await reader.get_many([endpoint]))[endpoint]
        assert observation["samples"] == 6 and observation["ok_rate"] == 1.0
        assert observation["p50_ms"] == observation["p95_ms"] == 100
        assert observation["hit_samples"] == 0 and observation["hit_rate"] is None
        assert not reader.pending([endpoint])
    finally:
        await reader.aclose()


async def test_async_per_success_uses_terminal_hits_including_failed_attempts(clients):
    endpoint = "wiza.people.email.find"
    ids = [await _record(endpoint, 200, 100, ago=timedelta(hours=1), cost=0)
           for _ in range(24)]
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).where(CallRecord.id.in_(ids)))).scalars().all()
        for n, row in enumerate(rows):
            row.hit = True if n < 12 else False if n < 20 else None
            db.add(row)
        await db.commit()
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    observation = (await PostgresEndpointObservationReader(session_maker).get_many([endpoint]))[endpoint]
    assert observation["hit_samples"] == 20
    assert observation["hit_rate"] == 0.6


async def test_the_reader_stays_unavailable_until_the_worker_has_caught_up(clients, monkeypatch):
    """No worker means unknown observations, never an audit scan or incomplete statistics."""
    for _ in range(6):
        await _record(EP, 200, 100, ago=timedelta(hours=1))
    reader = PostgresEndpointObservationReader(session_maker)
    async def no_live_aggregate(*args, **kwargs):
        raise AssertionError("a missing or backlogged worker must not trigger a live aggregate")
    monkeypatch.setattr(stats, "observed", no_live_aggregate)
    with pytest.raises(EndpointObservationUnavailable):
        await reader.get_many([EP])
    assert await _cursor() is None

    # A run that stops on its row budget must not publish only the first two calls.
    partial = await catalog_stats.refresh(session_maker, max_rows=2, batch_rows=2, now=_now())
    assert partial["rows"] == 2 and not partial["caught_up"]
    assert (await _cursor()).caught_up_at is None
    with pytest.raises(EndpointObservationUnavailable):
        await reader.get_many([EP])

    drained = await catalog_stats.refresh(session_maker, now=_now())
    assert drained["rows"] == 4 and drained["caught_up"]
    assert (await _cursor()).caught_up_at is not None
    assert (await reader.get_many([EP]))[EP]["samples"] == 6


async def test_the_first_run_starts_inside_the_window_and_prunes_old_days(clients):
    """Bisection on the primary key finds the first row inside the window, so a backfill never
    reads a month-old page; a bucket that has fallen out of the window is deleted."""
    for _ in range(3):
        await _record(EP, 200, 100, ago=timedelta(days=40))
    first_inside = await _record(EP, 200, 100, ago=timedelta(days=20))
    for _ in range(5):
        await _record(EP, 200, 100, ago=timedelta(days=2))
    async with session_maker() as db:
        assert await catalog_stats._first_id_at(db, _now() - timedelta(days=stats.WINDOW_DAYS)) == first_inside
        # A stale bucket, as if the window had moved past it since a previous run.
        db.add(EndpointDayStat(endpoint_id=EP, day="2000-01-01", n=9, ok=9, latency_sample=[]))
        await db.commit()
    result = await catalog_stats.refresh(session_maker, now=_now())
    assert result["rows"] == 6                      # the three 40-day-old rows were never visited
    async with session_maker() as db:
        days = sorted((await db.execute(select(EndpointDayStat.day))).scalars().all())
    assert "2000-01-01" not in days and len(days) == 2
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP]["samples"] == 6


async def test_an_overlapping_run_cannot_erase_what_the_other_folded(clients):
    """A slow backfill still running when the next schedule fires: both runs take the cursor row
    lock batch by batch and interleave. A bucket value remembered by the first run from an
    earlier batch would be stale after the second run's fold, and upserting it would erase those
    rows for good, since the cursor is already past them. Every batch must re-read its buckets
    under the lock."""
    for _ in range(8):
        await _record(EP, 200, 100, ago=timedelta(hours=1))
    at = _now()

    class Interleaved:
        """The outer run's session factory; before its second batch, another run consumes two rows."""
        calls = 0

        def __call__(self):
            Interleaved.calls += 1
            return self._session(Interleaved.calls)

        @asynccontextmanager
        async def _session(self, n):
            if n == 2:
                intruder = await catalog_stats.refresh(session_maker, max_rows=2, batch_rows=2, now=at)
                assert intruder["rows"] == 2
            async with session_maker() as db:
                yield db

    outer = await catalog_stats.refresh(Interleaved(), batch_rows=4, now=at)
    assert outer["rows"] == 6 and outer["caught_up"]
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP]["samples"] == 8         # 4 (outer) + 2 (intruder) + 2 (outer), nothing erased


async def test_a_dead_worker_makes_observations_unavailable_without_a_live_scan(clients, monkeypatch):
    """An old worker degrades to unknown observations, preserving the request-time read bound."""
    for _ in range(6):
        await _record(EP, 200, 100, ago=timedelta(hours=1))
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    await _record(EP, 500, 100, ago=timedelta(minutes=30))      # never folded: the worker is gone
    reader = PostgresEndpointObservationReader(session_maker)
    assert (await reader.get_many([EP]))[EP]["samples"] == 6    # buckets, still trusted
    async with session_maker() as db:
        cursor = await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID)
        cursor.updated_at = _now() - timedelta(seconds=catalog_observations.STALE_AFTER_S + 60)
        db.add(cursor)
        await db.commit()
    async def no_live_aggregate(*args, **kwargs):
        raise AssertionError("a dead worker must not cause an audit scan")
    monkeypatch.setattr(stats, "observed", no_live_aggregate)
    with pytest.raises(EndpointObservationUnavailable):
        await reader.get_many([EP])


async def test_an_empty_audit_table_caught_up_immediately(clients):
    result = await catalog_stats.refresh(session_maker, now=_now())
    assert result == {"rows": 0, "buckets": 0, "caught_up": True, "cursor": 0,
                      "repaired": 0, "repair_failed": 0, "repair_pending": 0,
                      "repair_stuck": 0, "repair_oldest_s": 0}
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP]["samples"] == 0 and folded[EP]["ok_rate"] is None


def test_a_busy_day_keeps_a_uniform_latency_reservoir():
    """Past `LATENCY_SAMPLE` successful durations a day keeps a uniform sample, not the first N:
    the percentile of a 10,000-call day must reflect the whole day."""
    t = stats.Tally()
    rng = random.Random(7)
    at = datetime(2026, 9, 15)
    for ms in range(10_000):      # durations grow through the day
        assert t.fold(status_code=200, created_at=at, duration_ms=ms, hit=None,
                      cost_observed_micro=None, refused_by=None, rng=rng)
    assert t.latency_seen == 10_000 and len(t.latencies) == stats.LATENCY_SAMPLE
    published = stats.publish([EP], {EP: t}, now=at)[EP]
    assert 4_000 < published["p50_ms"] < 6_000
    assert published["p95_ms"] > 9_000


def test_a_busy_day_outweighs_a_quiet_one_in_the_merged_percentile():
    """Each day keeps at most `LATENCY_SAMPLE` durations, so ten thousand fast calls and four
    hundred slow ones would meet as equals in a plain concatenation and the window's p95 would
    be the slow day's. Weighted by the calls each sample stands for, the slow calls are under
    four percent of the window and the p95 stays fast."""
    fast, slow = stats.Tally(), stats.Tally()
    rng = random.Random(3)
    at = datetime(2026, 9, 15)
    for _ in range(10_000):
        fast.fold(status_code=200, created_at=at, duration_ms=1, hit=None, cost_observed_micro=None, refused_by=None, rng=rng)
    for _ in range(stats.LATENCY_SAMPLE):
        slow.fold(status_code=200, created_at=at, duration_ms=1000, hit=None, cost_observed_micro=None, refused_by=None, rng=rng)
    window = stats.merged([(EP, fast), (EP, slow)])[EP]
    assert window.latency_seen == 10_400 and len(window.latencies) == 2 * stats.LATENCY_SAMPLE
    assert window.percentile(0.50) == 1 and window.percentile(0.95) == 1
    assert window.percentile(0.99) == 1000
    # A single uniform sample is unaffected: no weights, the plain nearest rank.
    assert slow.percentile(0.95) == 1000 and fast.percentile(0.95) == 1


def test_merging_days_keeps_the_newest_success_and_every_count():
    a = stats.Tally(n=3, ok=2, bad=1, last_ok=datetime(2026, 9, 1), hits=1, hit_decided=2, latency_seen=2, latencies=[10, 20],
                    verdicts={"valid": 2, "unknown": 1})
    b = stats.Tally(n=4, ok=4, bad=0, last_ok=datetime(2026, 9, 3), paid_hits=2, free_misses=1, latency_seen=4, latencies=[30, 40, 50, 60],
                    verdicts={"valid": 1, "catch_all": 3})
    m = stats.merged([(EP, a), (EP, b)])[EP]
    assert (m.n, m.ok, m.bad, m.last_ok) == (7, 6, 1, datetime(2026, 9, 3))
    assert (m.hits, m.hit_decided, m.paid_hits, m.free_misses) == (1, 2, 2, 1)
    assert m.verdicts == {"valid": 3, "unknown": 1, "catch_all": 3}
    assert m.latency_seen == 6 and sorted(m.latencies) == [10, 20, 30, 40, 50, 60]


async def test_observed_from_drops_the_days_before_a_replaced_service(clients, monkeypatch):
    """An entry's `observed_from` keeps the folded days before it out of the published figures:
    the provider replaced the service, and those calls measured the old one."""
    from treg.domain.catalog import store as catalog_store
    for _ in range(6):
        await _record(EP, 502, 100, ago=timedelta(days=3))
    for _ in range(6):
        await _record(EP, 200, 100, ago=timedelta(minutes=5))
    await catalog_stats.refresh(session_maker, now=_now())
    reader = PostgresEndpointObservationReader(session_maker)
    assert (await reader.get_many([EP]))[EP]["ok_rate"] == 0.5
    entry = catalog_store.load().by_id[EP]
    monkeypatch.setitem(entry, "observed_from", (_now() - timedelta(days=1)).strftime("%Y-%m-%d"))
    after = (await reader.get_many([EP]))[EP]
    assert after["samples"] == 6 and after["ok_rate"] == 1.0


VERIFY = "millionverifier.people.email.verify"


async def _bucket(endpoint_id: str) -> EndpointDayStat:
    async with session_maker() as db:
        return (await db.execute(select(EndpointDayStat).where(
            EndpointDayStat.endpoint_id == endpoint_id))).scalar_one()


async def test_the_fold_counts_verdict_words_per_day(clients):
    """Each word is counted under the same refusal rule as every other count. `unknown` is its
    own word, never folded into a miss, and a call without a word adds none."""
    old = timedelta(days=2)
    for word, count in (("valid", 12), ("invalid", 5), ("catch_all", 3), ("unknown", 2)):
        for _ in range(count):
            await _record(VERIFY, 200, 100, ago=old, hit=word != "unknown", verdict=word)
    await _record(VERIFY, 200, 100, ago=old, hit=True)                        # no word: not counted
    await _record(VERIFY, 402, None, ago=old, refused_by="balance", verdict="valid")  # a refusal is no evidence
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    assert (await _bucket(VERIFY)).verdicts == {"valid": 12, "invalid": 5, "catch_all": 3, "unknown": 2}


async def test_verdict_counts_are_not_published_yet(clients):
    """Stored, not shown: the catalog observation an agent reads carries no verdict counts on
    either read path until the word mappings are proven."""
    for _ in range(stats.MIN_HIT_SAMPLES + 5):
        await _record(VERIFY, 200, 100, ago=timedelta(days=1), hit=True, verdict="valid")
    live = await _live([VERIFY])
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    folded = await PostgresEndpointObservationReader(session_maker).get_many([VERIFY])
    assert "verdicts" not in live[VERIFY] and "verdicts" not in folded[VERIFY]
    assert folded[VERIFY] == live[VERIFY]
    assert (await _bucket(VERIFY)).verdicts == {"valid": stats.MIN_HIT_SAMPLES + 5}


async def test_a_bucket_folded_before_verdicts_existed_reads_as_empty(clients):
    """`verdicts` is NULL on a bucket the worker wrote before the column; the next fold into it
    starts that day's words from the rows it reads."""
    day = (_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    async with session_maker() as db:
        db.add(EndpointDayStat(endpoint_id=VERIFY, day=day, n=3, ok=3, bad=0, verdicts=None))
        await db.commit()
    await _record(VERIFY, 200, 100, ago=timedelta(days=1), hit=True, verdict="valid")
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    async with session_maker() as db:
        bucket = await db.get(EndpointDayStat, (VERIFY, day))
    assert bucket.n == 4 and bucket.verdicts == {"valid": 1}


async def test_an_empty_answer_counts_against_a_strict_capability_on_both_paths(clients):
    """`empty_is_failure` (scrape, search, Google organic): a 2xx the adapter judged empty is the
    provider failing the job, so a provider that answers 200 to everything cannot keep a success
    rate it did not earn. The fold and the live query agree; other capabilities are unchanged."""
    from treg.domain.catalog import store as catalog_store
    strict, plain = "tinyfish.web.fetch", EP
    assert catalog_store.empty_is_failure(strict) and not catalog_store.empty_is_failure(plain)
    old = timedelta(days=2)
    for _ in range(3):
        await _record(strict, 200, 100, ago=old, hit=True)
    for _ in range(2):
        await _record(strict, 200, 100, ago=old, hit=False)     # empty page under a 200
    await _record(strict, 200, 100, ago=old, hit=None)          # no verdict: still a success
    for _ in range(6):
        await _record(plain, 200, 100, ago=old, hit=False)      # a plain miss is not a failure here
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]

    live = await _live([strict, plain])
    folded = await PostgresEndpointObservationReader(session_maker).get_many([strict, plain])
    assert folded[strict]["ok_rate"] == live[strict]["ok_rate"] == round(4 / 6, 4)
    assert folded[strict]["p50_ms"] == live[strict]["p50_ms"]
    assert folded[plain]["ok_rate"] == live[plain]["ok_rate"] == 1.0


async def test_a_rows_own_outcome_decides_before_its_status_on_both_paths(clients):
    """A v2 row's `outcome` is read before the status: a 4xx it declares a miss is judged as a
    miss, and a 2xx it declares an error is no success but, like a 4xx, is not held against the
    provider; `not_found` decides nothing. Rows without it keep the status rule, so the fold and
    the live query agree on a window that mixes both."""
    from treg.domain.catalog import store as catalog_store
    strict, plain = "contextdev.web.scrape", EP
    assert catalog_store.empty_is_failure(strict) and not catalog_store.empty_is_failure(plain)
    old = timedelta(days=2)
    for _ in range(3):
        await _record(strict, 200, 100, ago=old, hit=True, outcome="hit")
    await _record(strict, 200, 100, ago=old, hit=False, outcome="miss")       # blocked: fails here
    await _record(strict, 200, 100, ago=old, hit=False, outcome="not_found")  # the target's 404
    await _record(strict, 200, 100, ago=old, outcome="error")                 # maybe the caller's
    await _record(strict, 200, 100, ago=old, hit=False, outcome="error")      # and found nothing
    await _record(strict, 400, 100, ago=old, hit=False, outcome="miss")       # a declared 4xx miss
    await _record(strict, 200, 100, ago=old, hit=False)                       # before the column
    await _record(strict, 429, 100, ago=old)                                  # undecided status
    for _ in range(4):
        await _record(plain, 200, 100, ago=old, hit=True, outcome="hit")
    await _record(plain, 404, 100, ago=old, hit=False, outcome="miss")        # nothing found: answered
    await _record(plain, 200, 100, ago=old, outcome="error")
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]

    live = await _live([strict, plain])
    folded = await PostgresEndpointObservationReader(session_maker).get_many([strict, plain])
    assert folded == live
    assert live[strict]["samples"] == 10 and live[strict]["decided"] == 7
    assert live[strict]["ok_rate"] == round(3 / 7, 4)
    assert live[plain]["samples"] == 6 and live[plain]["decided"] == 5
    assert live[plain]["ok_rate"] == 1.0


async def test_a_failed_outcome_counts_against_the_endpoint_on_both_paths(clients):
    """`failed` is the provider's own failure under a 4xx (its declared failure body, or treg's own
    key refused): held against the endpoint whatever the status, while the same status without it
    stays the caller's. The fold and the live query agree."""
    old = timedelta(days=2)
    for _ in range(6):
        await _record(EP, 200, 100, ago=old)
    for _ in range(2):
        await _record(EP, 400, 100, ago=old, outcome="failed")
    await _record(EP, 403, 100, ago=old, outcome="failed")
    await _record(EP, 400, 100, ago=old)
    await _record(EP, 403, 100, ago=old)
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]

    live = await _live([EP])
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded == live
    assert live[EP]["samples"] == 11 and live[EP]["decided"] == 9
    assert live[EP]["ok_rate"] == round(6 / 9, 4)
    from treg.domain.catalog.stats import decided
    assert decided(400, None, "failed", False) == decided(403, None, "failed", True) == (False, True)


async def test_a_tool_whose_misses_alone_get_a_hit_is_rated_by_its_own_outcome(clients):
    """No adapter and an error status for a miss: the misses carry `hit=False`, the finds nothing.
    The row's `outcome` decides both where it can tell an empty 2xx, a miss stored without one is
    left out with the finds beside it, and a tool that cannot tell has no rate instead of 0%."""
    from treg.domain.catalog.results import hit_source
    judged, untold, adapted = "getxapi.x.post.detail", "lever.postings.get", EP2
    assert [hit_source(e) for e in (judged, untold, adapted)] == ["outcome", "none", "adapter"]
    old = timedelta(days=2)
    for ep in (judged, untold, adapted):
        for _ in range(18):
            await _record(ep, 200, 100, ago=old, hit=True if ep == adapted else None, outcome="hit")
        for _ in range(5):
            await _record(ep, 404, 100, ago=old, hit=False, outcome="miss")
        await _record(ep, 200, 100, ago=old, hit=False if ep == adapted else None, outcome="miss")
        for _ in range(4):
            await _record(ep, 404, 100, ago=old, hit=False)     # before the column
        for _ in range(3):
            await _record(ep, 200, 100, ago=old)                # a team's own key: nothing judged
    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]

    live = await _live([judged, untold, adapted])
    folded = await PostgresEndpointObservationReader(session_maker).get_many([judged, untold, adapted])
    assert folded == live
    assert (live[judged]["hit_rate"], live[judged]["hit_samples"]) == (0.75, 24)
    assert (live[untold]["hit_rate"], live[untold]["hit_samples"]) == (None, 0)
    assert (live[adapted]["hit_rate"], live[adapted]["hit_samples"]) == (round(18 / 28, 4), 28)
    assert {live[e]["ok_rate"] for e in live} == {1.0}, "only the hit rate reads it"


async def test_a_day_repair_reads_the_same_hit_source_as_the_fold(clients):
    ep, at = "getxapi.x.post.detail", _now()
    for outcome, hit in [("hit", None)] * 3 + [("miss", False)]:
        await _record(ep, 200 if hit is None else 404, 100, ago=timedelta(days=2), hit=hit, outcome=outcome)
    await catalog_stats.refresh(session_maker, now=at)
    day = (at - timedelta(days=2)).strftime("%Y-%m-%d")
    async with session_maker() as db:
        bucket = await db.get(EndpointDayStat, (ep, day))
        bucket.hits = bucket.hit_decided = 0
        await mark_dirty(db, [(ep, day)], now=at)
        await db.commit()
    assert (await catalog_stats.refresh(session_maker, now=at))["repaired"] == 1
    async with session_maker() as db:
        bucket = await db.get(EndpointDayStat, (ep, day))
        assert (bucket.hits, bucket.hit_decided) == (3, 4)


def test_a_declared_failure_body_is_judged_failed_for_a_routed_child_only():
    from treg.domain.catalog.results import judged_outcome
    retry = b'{"detail":{"code":400,"message":"Request failed. Please retry. Check the docs below"}}'
    child = {"routed_child": True}
    assert judged_outcome("tikhub.tiktok.user.profile", 400, retry, **child) == "failed"
    assert judged_outcome("tikhub.tiktok.user.profile", 400, b'{"detail":{"message":"bad uniqueId"}}', **child) is None
    assert judged_outcome("tikhub.twitter-web-fetch-search-timeline", 400, retry, **child) == "failed"
    assert judged_outcome("greenhouse.companies.jobs", 400, retry, **child) is None     # another provider's row
    # a direct call: the caller's own request can draw this answer, so it is stored as any 4xx is
    assert judged_outcome("tikhub.tiktok.user.profile", 400, retry) is None


def test_a_declaration_judges_only_what_it_decides():
    """`judged_outcome` speaks for the row's declaration: a status it does not name stays with the
    status rule."""
    import json

    from treg.domain.catalog.results import judged_outcome
    scrape = "contextdev.web.scrape"

    def answer(fmt: str, **part) -> bytes:
        empty = {"requested": False, "success": None, "data": None}
        doc = {f: dict(empty) for f in ("markdown", "html", "images", "screenshot")}
        doc[fmt] = {"requested": True, **part}
        return json.dumps(doc).encode()

    assert judged_outcome(scrape, 200, answer("markdown", success=True, data="# page")) == "hit"
    assert judged_outcome(scrape, 200, answer("screenshot", success=True, data="data:image/png;base64,AA")) == "hit"
    assert judged_outcome(scrape, 200, answer("html", success=False, error_code="NOT_FOUND")) == "not_found"
    assert judged_outcome(scrape, 200, answer("markdown", success=False, error_code="WEBSITE_NOT_FOUND")) == "not_found"
    assert judged_outcome(scrape, 200, answer("markdown", success=False, error_code="WEBSITE_BLOCKED")) == "miss"
    assert judged_outcome(scrape, 200, b'{"error": "bad key"}') == "error"
    assert judged_outcome(scrape, 429, b'{"message": "slow down"}') is None
    assert judged_outcome("greenhouse.companies.jobs", 404, b'{"status": 404}') == "miss"   # declared
    assert judged_outcome("greenhouse.companies.jobs", 500, b'{}') is None


def test_an_error_named_inside_a_200_is_a_miss_for_the_hit_verdict():
    from treg.domain.catalog.results import Result, classify
    assert Result("error", "provider_error", empty=True).hit is False   # an error and nothing found
    assert Result("error", "provider_error").hit is None       # an error beside real results
    page = b'{"results":[{"url":"https://x.test/a","text":"' + b"word " * 50 + b'"}],"errors":[{"url":"https://x.test/b","error":"page_not_found"}]}'
    gone = b'{"results":[],"errors":[{"url":"https://x.test/b","error":"page_not_found","status":404}]}'
    assert classify("tinyfish.web.fetch", 200, gone).hit is False
    assert classify("tinyfish.web.fetch", 200, page).hit is True, "a failed URL beside a page is still a page found"
    assert Result("error", "http_error").hit is None           # a failed call has no verdict
    assert Result("found", "adapter_hit").hit is True and Result("empty", "adapter_miss").hit is False


def test_every_strict_capability_tool_on_treg_key_has_a_verified_empty_rule():
    """`empty_is_failure` judges an answer only through a verified adapter and the endpoint's miss
    (the adapter's `miss`, or a v2 row's own rule). A
    scrape, search or Google organic tool served on treg's key without one would keep counting its
    empty 200s as successes while every covered provider counts them as failures: the measured
    success rate, and the ranking it drives, would favour the provider nobody judged. Tools that
    treg's key cannot call are judged for nobody (an own key's body is not read), so they are exempt."""
    from treg.domain.catalog import outcome
    from treg.domain.catalog import store as catalog_store
    cat = catalog_store.load()
    unjudged = []
    for ep in cat.endpoints:
        if ep.get("kind") == "routed" or not catalog_store.empty_is_failure(ep["id"]):
            continue
        if not cat.platform_eligible(ep):
            continue
        adapter = cat.adapters.get(ep["id"])
        if adapter is None or not adapter.verified or not (adapter.miss.strip() or outcome.declares_miss(ep)):
            unjudged.append(ep["id"])
    assert unjudged == [], f"add a verified adapter (route: false if it must not route) for {unjudged}"


async def test_fold_and_live_agree_on_first_choice_vs_fallback_calls(clients):
    """Both `Tally.fold` -> `EndpointDayStat` and live `stats.observed` exclude fallbacks from
    `ok_rate` and `decided` while preserving total `samples` and `ok`."""
    old = timedelta(days=2)
    for i in range(4):
        await _record(EP, 200, 120, ago=old, call_ref=f"d{i}")
    await _record(EP, 500, 120, ago=old, call_ref="r0a:r0")
    await _record(EP, 200, 120, ago=old, call_ref="q1:r2", routed_fallback=False)
    await _record(EP, 502, 120, ago=old, call_ref="r0b:r0", routed_fallback=True)
    for i in range(5):
        await _record(EP, 502, 120, ago=old, call_ref=f"fb{i}:r1")
    await _record(EP, 200, 120, ago=old, call_ref="fb_ok:r3")
    await _record(EP, 200, 120, ago=old, call_ref="poll:r1:p1")

    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    live = await _live([EP])
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP] == live[EP]
    assert live[EP]["samples"] == 14
    assert live[EP]["decided"] == 7
    assert live[EP]["ok_rate"] == round(6 / 7, 4)
    bucket = await _bucket(EP)
    assert bucket.ok == 7 and bucket.fallback_ok == 1
    assert bucket.bad == 7 and bucket.fallback_bad == 6


async def test_renamed_endpoint_keeps_first_choice_counts_from_its_former_id(clients, monkeypatch):
    from treg.domain.catalog import store
    former = "some.former.id"
    monkeypatch.setitem(store.load().id_aliases, former, EP)
    old = timedelta(days=2)
    for _ in range(5):
        await _record(EP, 200, ago=old)
    await _record(former, 500, ago=old, routed_fallback=False)
    await _record(former, 200, ago=old, routed_fallback=True)
    await _record(former, 502, ago=old, call_ref="legacy:r1")

    assert (await catalog_stats.refresh(session_maker, now=_now()))["caught_up"]
    folded = await PostgresEndpointObservationReader(session_maker).get_many([EP])
    assert folded[EP]["samples"] == 8
    assert folded[EP]["decided"] == 6
    assert folded[EP]["ok_rate"] == round(5 / 6, 4)
