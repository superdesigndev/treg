"""The published Enrich Arena statistics, and the archived evidence of audit rows.

Nothing collects the statistics any more: `public_snapshot` serves the last publication kept in
`ArenaInsightState`. `_evidence` and `_evidence_pointers` read the exact request and answer of
calls for the shadow run and the replay corpus.
"""
from __future__ import annotations

import asyncio
import json
import zlib
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import Integer, String, column, select, text, values

from .. import archive, archive_bodies
from ..infra.db import session_maker
from ..models import ArchiveKey, ArchiveSnapshot, ArenaInsightState, CallRecord
from ..timeutil import utcnow_naive as now
from . import call_objects

WINDOW_DAYS = 30
MAX_BODY_BYTES = 2_000_000
# The longest one evidence statement may run on the primary.
STATEMENT_TIMEOUT_MS = 60_000


@asynccontextmanager
async def _bounded(session_factory):
    """A session whose first transaction cancels any statement over `STATEMENT_TIMEOUT_MS`."""
    async with session_factory() as db:
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
        yield db


def _empty(at):
    return {"version": 2, "status": "warming", "since": (at - timedelta(days=WINDOW_DAYS)).isoformat() + "Z",
            "until": at.isoformat() + "Z", "updated_at": None, "rows": []}


async def public_snapshot(session_factory=session_maker):
    from .arena_verification_insights import public_snapshot as verification_snapshot
    snapshot = ArenaInsightState.payload
    async with session_factory() as db:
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
    # Metadata and exact-version selection use a short session: no connection survives across
    # object reads, including DB fallback.
    async with _bounded(session_factory) as db:
        old_way, in_objects = await _by_place(db, records)
        keymap, pointers, _ = await _evidence_pointers(db, old_way)
    semaphore = asyncio.Semaphore(8)
    async def load(pair, pointer):
        async with semaphore:
            try:
                raw = await archive_bodies.read(
                    pointer, "arena", session_factory=partial(_bounded, session_factory))
            except zlib.error:
                # One corrupt body must not stop the whole batch.
                raw = None
            return pair, _decode(raw, None)
    async def load_object(r):
        async with semaphore:
            try:
                frame = await call_objects.read(r, session_factory=partial(_bounded, session_factory))
            except call_objects.Unreachable:
                frame = None
            if frame is None or frame.request.data is None:
                return r.id, None
            # Decoded here: a frame is far larger than what is kept of it until the batch ends.
            return r.id, (_query(frame.facts["url"]), _decode(frame.request.data or None, None) or {},
                          _decode(frame.answer.data, None))
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(load(pair, pointer)) for pair, pointer in pointers.items()]
        objects = [group.create_task(load_object(r)) for r in in_objects]
    bodies = dict(task.result() for task in tasks)
    result = {call_id: found for call_id, found in (task.result() for task in objects) if found is not None}
    for r in old_way:
        k = keymap.get(r.archive_key_hash)
        if k is None or k.endpoint_id != r.endpoint_id:
            continue
        query = _query(k.req_url)
        request_body, omitted = archive.stored_request_body(k.req_body)
        if omitted is not None:
            continue
        body = _decode(request_body, None) if request_body else {}
        result[r.id] = (query, body or {}, bodies.get((k.id, r.archive_content_hash)))
    return result


def _query(url: str) -> dict[str, str]:
    return {name: values[-1] for name, values in parse_qs(urlsplit(url).query, keep_blank_values=True).items()}


async def _by_place(db, records) -> tuple[list, list]:
    """The records as their rows are now -> (those in the archive's tables, those in an object of their
    own). The hashes they were read with are not used: after an erasure those could still lead to
    another call's copy of the same question."""
    if not records:
        return [], []
    made = [r.created_at for r in records]
    rows = (await db.execute(select(
        CallRecord.id, CallRecord.org_id, CallRecord.call_ref, CallRecord.endpoint_id, CallRecord.archive_key_hash,
        CallRecord.archive_content_hash, CallRecord.request_text.is_not(None).label("in_object")).where(
        CallRecord.id.in_([r.id for r in records]), CallRecord.created_at.between(min(made), max(made))))).all()
    return [r for r in rows if not r.in_object], [r for r in rows if r.in_object]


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
