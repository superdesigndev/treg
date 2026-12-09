"""Incremental, database-backed Arena analytics. No upstream calls or request-path scans.

The collector is scheduled work, not web-process work: `treg-worker arena insights` runs
`drain()` on a cron, one process at a time. It used to be a coroutine started by every control/all
lifespan, which meant every web process (and every extra instance during a deploy) contending for
the same `ArenaInsightState` row lock and each walking `callrecord` on the database the money path
depends on. The web service keeps only `public_snapshot`, a primary-key read of the last published
aggregate.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import zlib
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import Integer, String, column, delete, func, literal_column, or_, select, text, true, update, values

from ..domain import arena, arena_insights as rules
from .. import archive, archive_bodies
from ..domain import asynctasks
from ..domain.catalog import store
from ..infra.db import commit_loss_tolerant, session_maker
from ..models import ArenaInsightState, ArenaObservation, ArenaObservationDay, ArchiveKey, ArchiveSnapshot, CallRecord
from ..timeutil import utcnow_naive as now

WINDOW_DAYS = 30
# A 30-day leaderboard does not need minutes.
REFRESH_SECONDS = 1800
BATCH_SIZE = 100
# The most audit ids one batch reads past its cursor, and how late a row may be written after
# its `created_at` and still be counted in its cycle (the rewind's own allowance).
SCAN_SPAN = 200_000
LATE = timedelta(minutes=10)
MAX_BODY_BYTES = 2_000_000
# The longest one collector statement may run on the primary.
STATEMENT_TIMEOUT_MS = 60_000
# Facts one backfill transaction folds, facts one prune statement deletes, and how long one pass
# spends deleting.
BACKFILL_ROWS = 2_000
PRUNE_ROWS = 2_000
PRUNE_SECONDS = 20.0
# `ArenaInsightState.rolled_until` once every fact of the version is in its day rows.
ALL_ROLLED = datetime(9999, 1, 1)
log = logging.getLogger(__name__)


@asynccontextmanager
async def _bounded(session_factory):
    """A session whose first transaction cancels any statement over `STATEMENT_TIMEOUT_MS`."""
    async with session_factory() as db:
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
        yield db


def _catalog():
    cat = store.load()
    endpoints = {eid: ep for eid, ep in cat.by_id.items()
                 if ep.get("capability") in arena.TASKS and ep.get("capability") not in arena.DISCOVERY_TASKS and eid in cat.adapters
                 and cat.adapters[eid].verified and cat.adapters[eid].route and ep.get("provider") not in {"treg", "wrangle"}
                 and eid not in arena.EXCLUDED and _first_answer_judged(ep) and ".bulk" not in eid}
    return cat, endpoints, _version()


def _version() -> str:
    return hashlib.sha256(json.dumps([rules.RULES_VERSION, arena.VERSION]).encode()).hexdigest()


def _first_answer_judged(ep: dict) -> bool:
    """Insights judge the archived first answer. An async row's first answer is a task id, unless
    the row declares that it usually answers at once (`terminal_on_submission`)."""
    return not ep.get("async") or ep["async"].get("terminal_on_submission") is True


def _insert(db, model):
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(model)


def _empty(at):
    return {"version": 2, "status": "warming", "since": (at - timedelta(days=WINDOW_DAYS)).isoformat() + "Z",
            "until": at.isoformat() + "Z", "updated_at": None, "refresh_seconds": REFRESH_SECONDS, "rows": []}


async def public_snapshot(session_factory=session_maker):
    # Read only saved snapshots; never scan raw audit evidence on a page request.
    from .arena_verification_insights import public_snapshot as verification_snapshot
    _, _, version = _catalog()
    async with session_factory() as db:
        state = await db.get(ArenaInsightState, version)
        saved = state.payload if state else None
        if not saved:
            # A new catalog version must not blank the page during its first pass.
            # The cursor's updated_at is cleared on refresh, so order by the
            # publication timestamp inside the retained payload instead.
            snapshot = ArenaInsightState.payload
            saved = (await db.execute(select(snapshot).where(
                snapshot["version"].as_integer() == 2,
                snapshot["status"].as_string() == "ready",
                snapshot["updated_at"].as_string().is_not(None),
            ).order_by(snapshot["updated_at"].as_string().desc(), ArenaInsightState.id)
                .limit(1))).scalar_one_or_none()
        payload = dict(saved) if saved else _empty(now())
        payload["verification"] = await verification_snapshot(db)
        return payload


def _decode(raw, enc):
    if raw is None:
        return None
    try:
        if enc == "zlib":
            decoder = zlib.decompressobj()
            raw = decoder.decompress(raw, MAX_BODY_BYTES + 1)
            if not decoder.eof or decoder.unconsumed_tail:
                return None
        if len(raw) > MAX_BODY_BYTES:
            return None
        return json.loads(raw)
    except (ValueError, UnicodeError, zlib.error, TypeError):
        return None


async def _evidence(records, session_factory=session_maker):
    # Metadata and exact-version selection use a short session. Neither the cursor lock nor
    # another request-owned connection may survive across object reads, including DB fallback.
    async with _bounded(session_factory) as db:
        keymap, pointers, _ = await _evidence_pointers(db, records)
    semaphore = asyncio.Semaphore(8)
    async def load(pair, pointer):
        async with semaphore:
            try:
                raw = await archive_bodies.read(
                    pointer, "arena", session_factory=partial(_bounded, session_factory))
            except zlib.error:
                # Decompression now happens in the common reader. Preserve _decode's previous
                # per-record handling so one corrupt DB body cannot stop the entire collector.
                raw = None
            return pair, _decode(raw, None)
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(load(pair, pointer)) for pair, pointer in pointers.items()]
    bodies = dict(task.result() for task in tasks)
    result = {}
    for r in records:
        k = keymap.get(r.archive_key_hash)
        if k is None or k.endpoint_id != r.endpoint_id:
            continue
        query = {name: values[-1] for name, values in parse_qs(urlsplit(k.req_url).query, keep_blank_values=True).items()}
        request_body, omitted = archive.stored_request_body(k.req_body)
        if omitted is not None:
            continue
        body = _decode(request_body, None) if request_body else {}
        result[r.id] = (query, body or {}, bodies.get((k.id, r.archive_content_hash)))
    return result


async def _evidence_pointers(db, records, path="arena"):
    """The archive key of each record's question, and a body pointer and media type for the exact
    answer it received. `path` names the reader in the body-read switches and diagnostics."""
    keys = {r.archive_key_hash for r in records if r.archive_key_hash}
    if not keys:
        return {}, {}, {}
    # Read request metadata separately so explicit 404s can still be classified without a body.
    ak = (await db.execute(select(ArchiveKey).where(ArchiveKey.key_hash.in_(keys)))).scalars().all()
    keymap = {k.key_hash: k for k in ak}
    pairs = sorted({(keymap[r.archive_key_hash].id, r.archive_content_hash) for r in records
                    if r.archive_key_hash in keymap and r.archive_content_hash})
    # Only the newest carrier for each exact key/content pair; never substitute the latest answer.
    snaps = []
    if pairs:
        # Look up each request's newest matching version through the existing (key_id, version)
        # index. A large OR over key/content pairs can repeatedly scan the global content index
        # for common responses (e.g. identical verifier verdicts) before intersecting by key.
        wanted = values(column("key_id", Integer), column("content_hash", String)).data(pairs).cte("wanted")
        latest = (select(ArchiveSnapshot.id).where(ArchiveSnapshot.key_id == wanted.c.key_id,
            ArchiveSnapshot.content_hash == wanted.c.content_hash).order_by(ArchiveSnapshot.version.desc())
            .limit(1).correlate(wanted).scalar_subquery())
        snaps = (await db.execute(select(ArchiveSnapshot).options(*archive_bodies.read_options(path))
            .where(ArchiveSnapshot.id.in_(select(latest).select_from(wanted))))).scalars().all()
    pointers, media = {}, {}
    for snap in snaps:
        if snap.size_bytes > MAX_BODY_BYTES:
            continue
        try:
            pointers[snap.key_id, snap.content_hash] = await archive_bodies.pointer(db, snap, path)
        except zlib.error:
            # In DB mode the pointer loads/decompresses bytes before releasing this session.
            continue
        media[snap.key_id, snap.content_hash] = snap.media_type
    return keymap, pointers, media


def _window_start(until: datetime) -> datetime:
    """The window in whole UTC days: the start of the day `WINDOW_DAYS` before `until`."""
    return (until - timedelta(days=WINDOW_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)


_FACT = (ArenaObservation.id, ArenaObservation.task, ArenaObservation.input, ArenaObservation.endpoint,
         ArenaObservation.request_hash, ArenaObservation.category, ArenaObservation.duration_ms,
         ArenaObservation.created_at)
_COUNTS = ("hits", "misses", "excluded", "unresolved", "unique_requests", "unique_hits", "timed_hits")


class _Fact(NamedTuple):
    """One observation, in the column order of `_FACT`."""

    id: int
    task: str
    input: str
    endpoint: str
    request_hash: str
    category: str
    duration_ms: int | None
    created_at: datetime

    @property
    def request(self) -> tuple[str, str, str] | None:
        """What the unique-request rate counts once, or None when this fact decides nothing."""
        if self.input == "unknown" or not self.request_hash or self.category not in ("hit", "miss"):
            return None
        return self.endpoint, self.input, self.request_hash


class _Deltas:
    """Changes to the day rows, by (task, input, endpoint, day)."""

    def __init__(self, start: datetime):
        self.start = start
        self.days: dict[tuple, dict] = {}

    def _day(self, fact: _Fact) -> dict | None:
        if fact.input == "unknown" or fact.created_at < self.start:
            return None
        return self.days.setdefault((fact.task, fact.input, fact.endpoint, fact.created_at.date().isoformat()),
            {"counts": Counter(), "durations": Counter(), "first_at": fact.created_at, "last_at": fact.created_at})

    def observation(self, fact: _Fact, sign: int) -> None:
        if (day := self._day(fact)) is None:
            return
        counts = day["counts"]
        if fact.category in ("hit", "miss"):
            counts["hits" if fact.category == "hit" else "misses"] += sign
        else:
            counts["excluded" if fact.category.startswith("excluded_") else "unresolved"] += sign
        if fact.category == "hit" and fact.duration_ms is not None and fact.duration_ms >= 0:
            counts["timed_hits"] += sign
            day["durations"][str(rules.duration_bucket(fact.duration_ms))] += sign
        day["first_at"] = min(day["first_at"], fact.created_at)
        day["last_at"] = max(day["last_at"], fact.created_at)

    def unique(self, fact: _Fact, sign: int) -> None:
        if (day := self._day(fact)) is not None:
            day["counts"]["unique_requests"] += sign
            day["counts"]["unique_hits"] += sign * (fact.category == "hit")

    async def apply(self, db, version: str) -> None:
        """The caller holds the state row's lock, which serializes every writer of day rows."""
        if not self.days:
            return
        D = ArenaObservationDay
        found = (await db.execute(select(D).where(D.version == version,
            D.endpoint.in_({key[2] for key in self.days}), D.day.in_({key[3] for key in self.days})))).scalars()
        rows = {(row.task, row.input, row.endpoint, row.day): row for row in found}
        for key, change in self.days.items():
            row = rows.get(key)
            if row is None:
                task, inp, endpoint, day = key
                row = D(version=version, endpoint=endpoint, task=task, input=inp, day=day,
                        first_at=change["first_at"], last_at=change["last_at"])
            for name in _COUNTS:
                if change["counts"][name]:
                    setattr(row, name, getattr(row, name) + change["counts"][name])
            if any(change["durations"].values()):
                durations = Counter(row.durations)
                durations.update(change["durations"])
                row.durations = {bucket: count for bucket, count in durations.items() if count}
            row.first_at = min(row.first_at, change["first_at"])
            row.last_at = max(row.last_at, change["last_at"])
            db.add(row)


def latest_decided_query(version: str, requests, start: datetime):
    """Each request's latest decided fact since `start`: one descending probe of
    `ix_arenaobservation_request` per request."""
    O = ArenaObservation
    wanted = values(column("endpoint", String), column("input", String), column("request_hash", String)
                    ).data(sorted(requests)).cte("wanted")
    latest = (select(O.id).where(O.version == version, O.endpoint == wanted.c.endpoint, O.input == wanted.c.input,
        O.request_hash == wanted.c.request_hash, O.category.in_(["hit", "miss"]), O.created_at >= start)
        .order_by(O.created_at.desc(), O.id.desc()).limit(1).correlate(wanted).scalar_subquery())
    return select(*_FACT).where(O.id.in_(select(latest).select_from(wanted)))


async def _latest_decided(db, version, requests, start) -> list[_Fact]:
    if not requests:
        return []
    return [_Fact(*row) for row in (await db.execute(latest_decided_query(version, requests, start))).all()]


async def _store(db, version: str, observations: list[dict], start: datetime) -> None:
    """Upsert a batch's facts and move the day rows by the difference. A revisited fact's old
    contribution is taken out before its new one goes in. A request counts once, on the day of its
    latest decided fact, so its place is read before and after the upsert."""
    if not observations:
        return
    O = ArenaObservation
    new = [_Fact(**{name: o[name] for name in _Fact._fields}) for o in observations]
    old = [_Fact(*row) for row in (await db.execute(select(*_FACT).where(
        O.version == version, O.id.in_([fact.id for fact in new])))).all()]
    requests = {fact.request for fact in (*old, *new) if fact.request}
    deltas = _Deltas(start)
    for fact in old:
        deltas.observation(fact, -1)
    for fact in new:
        deltas.observation(fact, 1)
    for fact in await _latest_decided(db, version, requests, start):
        deltas.unique(fact, -1)
    stmt = _insert(db, O).values(observations)
    await db.execute(stmt.on_conflict_do_update(index_elements=["id"],
        set_={k: getattr(stmt.excluded, k) for k in observations[0] if k != "id"}))
    for fact in await _latest_decided(db, version, requests, start):
        deltas.unique(fact, 1)
    await deltas.apply(db, version)


async def _backfill(db, state: ArenaInsightState) -> bool:
    """Fold the next `BACKFILL_ROWS` facts, in `created_at` order, that no day row holds yet; True
    once none is left. Nothing is collected until then, so a request's latest fact cannot move."""
    O, D = ArenaObservation, ArenaObservationDay
    start = _window_start(state.scan_until)
    if state.rolled_until is None:
        await db.execute(delete(D).where(D.version == state.id))
    before_window = start - timedelta(microseconds=1)
    after = max(state.rolled_until or before_window, before_window)
    last = (await db.execute(select(O.created_at).where(O.version == state.id, O.created_at > after)
        .order_by(O.created_at).offset(BACKFILL_ROWS - 1).limit(1))).scalar_one_or_none()
    chunk = [O.version == state.id, O.created_at > after]
    if last is not None:
        chunk.append(O.created_at <= last)
    facts = [_Fact(*row) for row in (await db.execute(
        select(*_FACT).where(*chunk).order_by(O.created_at))).all()]
    deltas = _Deltas(start)
    for fact in facts:
        deltas.observation(fact, 1)
    latest = {fact.id for fact in await _latest_decided(
        db, state.id, {fact.request for fact in facts if fact.request}, start)}
    for fact in facts:
        if fact.id in latest:
            deltas.unique(fact, 1)
    await deltas.apply(db, state.id)
    state.rolled_until = last or ALL_ROLLED
    db.add(state)
    return last is None


async def _aggregate(db, version, until, endpoints):
    """The public payload, summed from the window's day rows."""
    D = ArenaObservationDay
    start = _window_start(until)
    days = (await db.execute(select(D).where(D.version == version, D.endpoint.in_(endpoints),
                                             D.day >= start.date().isoformat()))).scalars().all()
    totals: dict[tuple, Counter] = {}
    durations: dict[tuple, Counter] = {}
    for day in days:
        key = (day.task, day.input, day.endpoint)
        totals.setdefault(key, Counter()).update({name: getattr(day, name) for name in _COUNTS})
        durations.setdefault(key, Counter()).update(day.durations)
    rows = []
    for (task, inp, endpoint), n in totals.items():
        unique = n["unique_requests"]
        if not (n["hits"] or n["misses"] or n["excluded"] or n["unresolved"]):
            continue
        rows.append({"task": task, "input": inp, "endpoint": endpoint, "provider": endpoint.split(".")[0],
            "hits": n["hits"], "misses": n["misses"], "unique_requests": unique,
            "unique_rate": round(100 * n["unique_hits"] / unique, 2) if unique else None,
            "median_hit_ms": rules.median_duration(durations[task, inp, endpoint]),
            "timed_hits": n["timed_hits"], "excluded": n["excluded"], "unresolved": n["unresolved"]})
    return {**_empty(until), "status": "ready", "updated_at": now().isoformat() + "Z",
            "since": start.isoformat() + "Z",
            "observed_since": min(day.first_at for day in days).isoformat() + "Z" if days else None,
            "observed_until": max(day.last_at for day in days).isoformat() + "Z" if days else None,
            "rows": sorted(rows, key=lambda r: (r["task"], r["input"], r["endpoint"]))}


async def collect_batch(session_factory=session_maker):
    """Read evidence outside transactions; validate the sampled cursor before publishing a batch.

    Runs inside the `treg-worker` process, whose only pool is the API one (nothing else shares it
    there); it is never awaited by a request handler.
    """
    cat, endpoints, version = _catalog()
    current = now()
    async with _bounded(session_factory) as db:
        stmt = _insert(db, ArenaInsightState).values(id=version, cursor=0, resume_cursor=0,
            scan_until=current - timedelta(seconds=60), updated_at=None, payload={})
        await db.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
        state = (await db.execute(select(ArenaInsightState).where(ArenaInsightState.id == version).with_for_update())).scalar_one()
        if state.rolled_until != ALL_ROLLED and not await _backfill(db, state):
            await commit_loss_tolerant(db)
            return True
        if state.updated_at:
            if (current - state.updated_at).total_seconds() < REFRESH_SECONDS:
                await commit_loss_tolerant(db)
                return False
            # Freeze a fresh cutoff for this cycle, while keeping the prior public payload.
            state.scan_until = current - timedelta(seconds=60)
            state.updated_at = None
            state.resume_cursor = state.cursor
        until = state.scan_until
        cursor = state.cursor
        await commit_loss_tolerant(db)

    async with _bounded(session_factory) as db:
        window = (CallRecord.created_at >= until - timedelta(days=WINDOW_DAYS), CallRecord.created_at < until)
        if db.bind.dialect.name == "postgresql":
            span = await _batch_span(db, cursor, until)
            ids = (await db.execute(batch_ids_query(endpoints, span.start, span.end, window))
                   ).scalars().all() if span.end > span.start else []
            records = (await db.execute(select(CallRecord).where(CallRecord.id.in_(ids))
                .order_by(CallRecord.id))).scalars().all() if ids else []
        else:
            # SQLite has no LATERAL; its test tables are small enough for the plain question.
            records = (await db.execute(select(CallRecord).where(CallRecord.id > cursor, *window,
                CallRecord.endpoint_id.in_(endpoints)).order_by(CallRecord.id).limit(BATCH_SIZE))).scalars().all()
            ids = [record.id for record in records]
            span = _Span(cursor, None, False)
        if len(ids) == BATCH_SIZE:
            next_cursor, backlog = ids[-1], True
        elif span.end is not None:
            # Every row of the window in the span has been read: the next batch starts after it.
            next_cursor, backlog = max(cursor, span.end), span.more
        else:
            next_cursor, backlog = (ids[-1] if ids else cursor), False
    evidence = await _evidence(records, session_factory)

    async with _bounded(session_factory) as db:
        state = (await db.execute(select(ArenaInsightState).where(
            ArenaInsightState.id == version).with_for_update())).scalar_one()
        # Another worker may have published while this batch fetched R2. Its cursor/cycle wins;
        # discard our speculative evidence instead of skipping records or overwriting the snapshot.
        if state.cursor != cursor or state.scan_until != until or state.updated_at is not None \
                or state.rolled_until != ALL_ROLLED:
            return True
        observations = []
        for record in records:
            ep = endpoints[record.endpoint_id]
            row = {name: getattr(record, name) for name in ("kind", "cached", "credential_tier", "refused_by",
                   "error_request", "error_response", "status_code", "path", "method", "endpoint_id", "params_hash")}
            try:
                inp, category = rules.classify_record(row, ep, cat.adapters[record.endpoint_id],
                                                    cat.contracts[ep["capability"]], evidence.get(record.id))
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                # A malformed archived request/response must not pin the cursor forever.
                inp, category = "unknown", "unresolved_evidence"
            if category in ("hit", "miss") and not record.params_hash:
                category = "unresolved_identity"
            if (category in ("hit", "miss") and ep.get("async")
                    and not asynctasks.finished_on_submission(ep["async"], evidence[record.id][2])):
                # "Still working" is no answer yet: neither a hit nor a miss.
                category = "unresolved_pending"
            values = dict(id=record.id, version=version, endpoint=record.endpoint_id, task=ep["capability"],
                input=inp, request_hash=record.params_hash or "", category=category,
                duration_ms=record.duration_ms, created_at=record.created_at)
            observations.append(values)
        await _store(db, version, observations, _window_start(until))
        state.cursor = next_cursor
        if records:
            state.resume_cursor = max(state.resume_cursor or 0, records[-1].id)
        if not backlog:
            state.payload = await _aggregate(db, version, until, endpoints)
            state.updated_at = current
            # Revisit recent evidence for delayed archive writes / concurrent audit commits.
            rewind = (await db.execute(rewind_query(endpoints, until))).scalar_one()
            # Without a recent row the next cycle starts after the last row this one collected,
            # or where this one started: not at the end of a span it found empty, which can be
            # past the id of a row still being committed.
            resume = state.cursor if state.resume_cursor is None else state.resume_cursor
            state.cursor = max(0, rewind - 1) if rewind else resume
            state.resume_cursor = state.cursor
            state.scan_until = current - timedelta(seconds=60)
        db.add(state)
        await commit_loss_tolerant(db)
    return backlog


def _arena_endpoints(endpoints):
    return values(column("endpoint_id", String), name="arena_endpoint").data([(e,) for e in endpoints])


def batch_ids_query(endpoints, cursor: int, end: int, window):
    """The next `BATCH_SIZE` audit ids of the Arena's endpoints after `cursor`, up to `end`,
    whose rows are in `window`.

    Asked one endpoint at a time on `ix_callrecord_endpoint_id_id`, so it reads the Arena's own
    rows only. The one-query form (`endpoint_id IN (...) AND id > cursor ORDER BY id LIMIT n`) is
    planned as a walk of the primary key from the cursor that filters every row, the other
    endpoints' included, and finding fewer than `n` walks to the end of the table. The window
    is applied before each endpoint's limit, so rows outside it never take a batch's places."""
    arena = _arena_endpoints(endpoints)
    after = [CallRecord.endpoint_id == arena.c.endpoint_id, CallRecord.id > cursor,
             CallRecord.id <= end, *window]
    each = (select(CallRecord.id).where(*after).order_by(CallRecord.id).limit(BATCH_SIZE)
            .lateral("each_endpoint"))
    return (select(each.c.id).select_from(arena).join(each, true())
            .order_by(each.c.id).limit(BATCH_SIZE))


class _Span(NamedTuple):
    """The ids one batch reads after its cursor: up to `end`, and whether the cycle has more
    after it."""

    start: int
    end: int | None
    more: bool


async def _first_id_written_at(db, at: datetime, top: int) -> int | None:
    """The first audit id from which rows were written at or after `at`, or None when none was:
    a binary search on the primary key, one single-row probe a step. Ids follow the order rows
    were inserted, which follows `created_at` except for rows written late."""
    lo, hi = 1, top + 1
    while lo < hi:
        mid = (lo + hi) // 2
        row = (await db.execute(select(CallRecord.id, CallRecord.created_at)
                                .where(CallRecord.id >= mid).order_by(CallRecord.id).limit(1))).first()
        if row is None or row.created_at >= at:
            hi = mid
        else:
            lo = row.id + 1
    return lo if lo <= top else None


async def _batch_span(db, cursor: int, until: datetime) -> _Span:
    """At most `SCAN_SPAN` ids after the cursor, and no further than the last id the cycle cut
    off at `until` needs. Past the first row written at or after `until + LATE` every row was
    inserted after it and so written after `until`, as long as no row is inserted more than
    `LATE` after its `created_at` (the rewind's own allowance). So no batch reads past the
    cycle, however far `until` is behind."""
    top = (await db.execute(select(func.max(CallRecord.id)))).scalar() or 0
    after = await _first_id_written_at(db, until + LATE, top)
    last = top if after is None else after - 1
    end = min(last, cursor + SCAN_SPAN)
    return _Span(cursor, end, end < last)


def rewind_query(endpoints, until: datetime):
    """The first audit row of the Arena's endpoints in the ten minutes before `until`.

    Only the Arena's own endpoints are ever consumed, so it asks about those rows and rides
    `ix_callrecord_endpoint_id_created_at`; `callrecord` has no bare `created_at` index. It asks
    for `min(id + 0)`, not `min(id)`: PostgreSQL answers a bare `min(id)` by walking the primary
    key from the oldest row and filtering every row until one matches, which reaches the last
    ten minutes only after reading the whole table. Both ends are bounded: a cycle that took days
    to catch up would otherwise read every Arena row written since its cutoff."""
    return select(func.min(CallRecord.id + literal_column("0"))).where(
        CallRecord.endpoint_id.in_(endpoints),
        CallRecord.created_at >= until - LATE, CallRecord.created_at < until)


async def prune(session_factory=session_maker) -> None:
    """Drop facts older than the window being collected and everything of superseded versions.

    Runs every pass, backlog or not: tying it to publication let the table grow without bound
    while a backfill was unfinished. Facts go in statements of `PRUNE_ROWS` for at most
    `PRUNE_SECONDS`; what is left waits for the next pass. A superseded state row is kept until the
    current version has published, because `public_snapshot` falls back to it until then; its cursor
    and its day rows are reset before its facts go, so a rolled-back collector rebuilds them instead
    of publishing over the payload.
    """
    _, _, version = _catalog()
    O, D, S = ArenaObservation, ArenaObservationDay, ArenaInsightState
    async with _bounded(session_factory) as db:
        state = await db.get(S, version)
        start = _window_start(min(state.scan_until, now()) if state else now())
        ready = bool(state and state.payload.get("status") == "ready")
        # Locked first: a superseded collector still running can then not commit facts and day rows
        # between these statements.
        stale = (await db.execute(select(S.id).where(S.id != version).with_for_update())).scalars().all()
        await db.execute(delete(D).where(or_(D.version != version, D.day < start.date().isoformat())))
        if stale:
            await db.execute(update(S).where(S.id.in_(stale),
                (S.cursor != 0) | S.updated_at.is_not(None) | S.rolled_until.is_not(None))
                .values(cursor=0, resume_cursor=0, updated_at=None, rolled_until=None,
                        scan_until=now() - timedelta(seconds=60)))
            if ready:
                await db.execute(delete(S).where(S.id.in_(stale)))
        await commit_loss_tolerant(db)
    deadline = time.monotonic() + PRUNE_SECONDS
    await _delete_facts(session_factory, version, start, deadline)
    for superseded in (O.version < version, O.version > version):
        while time.monotonic() < deadline:
            async with _bounded(session_factory) as db:
                found = (await db.execute(select(O.version).where(superseded)
                                          .order_by(O.version).limit(1))).scalar_one_or_none()
            if found is None:
                break
            await _delete_facts(session_factory, found, None, deadline)


async def _delete_facts(session_factory, version: str, before: datetime | None, deadline: float) -> None:
    """Delete a version's facts, oldest first, up to `before` (None: all) or the deadline. Each
    statement starts at the last one's end, so none walks the index entries just deleted."""
    O = ArenaObservation
    reached = None
    while time.monotonic() < deadline:
        where = [O.version == version]
        if before is not None:
            where.append(O.created_at < before)
        if reached is not None:
            where.append(O.created_at >= reached)
        async with _bounded(session_factory) as db:
            found = (await db.execute(select(O.id, O.created_at).where(*where)
                                      .order_by(O.created_at).limit(PRUNE_ROWS))).all()
            if found:
                reached = found[-1].created_at
                # The current collector may have taken a superseded fact's id over meanwhile.
                await db.execute(delete(O).where(O.id.in_([row.id for row in found]), O.version == version))
                await commit_loss_tolerant(db)
        if len(found) < PRUNE_ROWS:
            return


async def drain(session_factory=session_maker, *, max_seconds: float = 110.0) -> dict:
    """One scheduled pass: collect batches until the backlog is empty or the time budget is spent.

    Sized for a two-minute cron: a pass that still has backlog at `max_seconds` stops and the next
    run resumes from the persisted cursor. The `REFRESH_SECONDS` gate inside `collect_batch` makes
    an early re-run a no-op, so overlapping schedules cannot double-collect. A failed prune or
    batch is logged and ends the pass; the last published aggregate stays in place.
    """
    started = time.monotonic()
    batches = 0
    try:
        await prune(session_factory)
    except Exception:
        log.exception("Arena observation prune failed; retaining the last database aggregate")
        return {"batches": 0, "backlog": True, "failed": True}
    while True:
        try:
            backlog = await collect_batch(session_factory)
        except Exception:
            log.exception("Arena observation refresh failed; retaining the last database aggregate")
            return {"batches": batches, "backlog": True, "failed": True}
        batches += 1
        if not backlog or time.monotonic() - started >= max_seconds:
            return {"batches": batches, "backlog": backlog, "failed": False}
