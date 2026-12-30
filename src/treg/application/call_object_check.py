"""Compare the calls of one endpoint with their objects (`treg-worker archive check-call-objects`;
docs/context/architecture/archive.md, "Call objects"). Read-only, and it tells counts only."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import load_only

from ..call_frames import FrameError
from ..domain.governance import call_object_jobs, call_removals
from ..infra import object_store
from ..infra.db import read_session_maker, session_maker
from ..models import CallRecord
from . import call_objects

_PAGE = 200
_AT_ONCE = 8
_REQUEST_TIMEOUT_S = 30.0
_BAD = ("parked", "missing", "unreadable", "differs", "unreachable")
_COLUMNS = (CallRecord.id, CallRecord.created_at, CallRecord.org_id, CallRecord.call_ref, CallRecord.endpoint_id,
            CallRecord.archive_key_hash, CallRecord.archive_content_hash, CallRecord.request_text)


async def run(endpoint_id: str, *, since: datetime, until: datetime, limit: int) -> dict:
    """The newest `limit` calls to the endpoint from `since` to `until`, one object read each.

    `ok`: the object is there and is of the question and the answer that the row names. `queued`: a worker
    has still to upload it. `erased`: it is to go. `parked` (no worker tries it again), `missing`, `unreadable`,
    `differs` and `unreachable` are failures. `answer_left_out` of the `ok` ones hold no answer, as a hash-only
    version. `tables` are kept in the archive's tables, or were shed by the writer and are kept nowhere: their
    rows look the same. `not_kept` have no hash either."""
    if (bucket := call_objects.store(timeout_s=_REQUEST_TIMEOUT_S)) is None:
        return {"error": "no bucket is configured (TREG_ARCHIVE_OBJECT_STORE_*)", "failed": 0}
    found: Counter[str] = Counter(dict.fromkeys(("ok", "queued", "erased", *_BAD, "answer_left_out", "tables", "not_kept"), 0))
    before, left, seen = (until, None), limit, 0
    while left > 0:
        at, row_id = before
        past = CallRecord.created_at < at if row_id is None else (
            (CallRecord.created_at < at) | ((CallRecord.created_at == at) & (CallRecord.id < row_id)))
        async with read_session_maker() as db:
            page = (await db.execute(
                select(CallRecord).options(load_only(*_COLUMNS))
                .where(CallRecord.endpoint_id == endpoint_id, CallRecord.created_at >= since,
                       CallRecord.created_at <= at, past)
                .order_by(CallRecord.created_at.desc(), CallRecord.id.desc()).limit(min(_PAGE, left)))).scalars().all()
        seen += len(page)
        in_objects = [call for call in page if call.request_text is not None]
        for call in page:
            if call.request_text is None:
                found["tables" if call.archive_key_hash else "not_kept"] += 1
        for start in range(0, len(in_objects), _AT_ONCE):
            for results in await asyncio.gather(*(_judge(bucket, call) for call in in_objects[start:start + _AT_ONCE])):
                found.update(results)
        if len(page) < _PAGE:
            break
        left, before = left - len(page), (page[-1].created_at, page[-1].id)
    result = {"endpoint": endpoint_id, "since": since.isoformat(), "until": until.isoformat(), **found,
              "failed": sum(found[bad] for bad in _BAD)}
    return result if seen else result | {"error": "no call to this endpoint in this time"}


async def _judge(bucket: object_store.CallObjectStore, call: CallRecord) -> list[str]:
    name = object_store.call_name(call.org_id, call.call_ref)
    try:
        if (data := await bucket.get_call(name)) is None:
            if (instead := await _why_not_there(call)) is not None:
                return [instead]
            data = await bucket.get_call(name)      # a worker can have uploaded it since the first look
    except Exception:  # noqa: BLE001 - counted, and storage's own words can name the call
        return ["unreachable"]
    if data is None:
        return ["missing"]
    try:
        frame, _ = await call_objects.usable(call, data)
    except FrameError:
        return ["unreadable"]
    except call_objects.OtherCall:
        return ["differs"]
    return ["ok"] if frame.answer.data is not None else ["ok", "answer_left_out"]


async def _why_not_there(call: CallRecord) -> str | None:
    """`queued`, `parked` or `erased`, by the primary: the replica can be behind."""
    async with session_maker() as db:
        if await call_removals.erased(db, [(call.org_id, call.call_ref, None)]):
            return "erased"
        if (waits := await call_object_jobs.waits(db, call.org_id, call.call_ref)) is not None:
            return waits
        kept = (await db.execute(select(CallRecord.request_text.is_not(None)).where(
            CallRecord.id == call.id, CallRecord.created_at == call.created_at))).scalar()
    return None if kept else "erased"       # a team's own erasure clears the row and lists it later
