"""Read the stored object of one call (docs/context/architecture/archive.md, "Call objects").

Start from a call row that the reader may see and whose `request_text` is not NULL, never from a name
somebody gave. The caller holds no database connection: these reads open their own."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from datetime import datetime, timedelta

from .. import call_frames
from ..call_frames import Frame, FrameError
from ..config import get_settings
from ..domain.governance import call_object_jobs, call_removals
from ..infra import object_store
from ..infra.db import session_maker
from ..models import CallRecord
from ..timeutil import utcnow_naive

log = logging.getLogger("treg.call_objects")

# A process cannot see an upload that another one still has in hand, so a younger call that is not
# found may still come.
UPLOADED_WITHIN = timedelta(minutes=10)
# How a `request_text` ends that was cut to its bound: the whole request is in the object.
CUT = "...[cut]"
_ATTEMPTS = 2   # within the one read timeout
_TRANSIENT = {"timeout", "rate_limited", "upstream_error", "store_error"}
# What a reader takes from a frame's facts; its writer sets them all.
_FACTS = {"called_at", "endpoint_id", "key_hash", "method", "url", "status_code", "media_type", "fetched_at"}

_store_override: object_store.CallObjectStore | None = None
_stores: dict[tuple, object_store.CallObjectStore] = {}


class Unreachable(Exception):
    """Object storage did not say whether the call is there."""


class OtherCall(Exception):
    """A whole frame, but not of the question and the answer that the row names."""


def use_store(store: object_store.CallObjectStore | None) -> None:
    """Tests: read from `store` (None restores the configured one)."""
    global _store_override
    _store_override = store


def store(*, timeout_s: float | None = None) -> object_store.CallObjectStore | None:
    """The bucket, or None while none is configured. Opened whenever one is, whatever says which calls
    are written there: those already written must stay readable. `timeout_s` bounds each request, by
    default as long as a reader waits."""
    if _store_override is not None:
        return _store_override
    s = get_settings()
    if not object_store.configured(s):
        return None
    timeout_s = timeout_s or s.archive_r2_read_timeout_s
    made_of = (s.archive_object_store_endpoint, s.archive_object_store_bucket,
               s.archive_object_store_access_key_id, timeout_s)
    if made_of not in _stores:
        _stores[made_of] = object_store.build_r2(s, max_body_bytes=call_frames.MAX_FRAME_BYTES, timeout_s=timeout_s)
    return _stores[made_of]


def may_still_come(created_at: datetime) -> bool:
    return created_at > utcnow_naive() - UPLOADED_WITHIN


async def usable(call: CallRecord, data: bytes) -> tuple[Frame, datetime]:
    """The frame that is of this row's call, and when that began. Raises `FrameError` or `OtherCall`."""
    frame = await asyncio.to_thread(call_frames.unpack, data, org_id=call.org_id, call_ref=call.call_ref)
    if _FACTS - frame.facts.keys():
        raise FrameError("malformed")
    at = began_at(frame)
    if (frame.facts["endpoint_id"], frame.facts["key_hash"], frame.answer.sha256) != (
            call.endpoint_id, call.archive_key_hash, call.archive_content_hash):
        raise OtherCall("another question or answer than its row names")
    return frame, at


async def read(call: CallRecord, *, session_factory: Callable = session_maker) -> Frame | None:
    """The frame of the call that this row is of, or None when there is none that can be used. Raises
    `Unreachable`."""
    # A worker can move the frame from the queue to storage between the first look and the second, and
    # an uploader can hand it to the queue after the first, all the more while storage fails.
    unreachable = None
    queued = await _queued(call, session_factory)
    data = queued.body if queued else None
    if queued is None:
        try:
            data = await _stored(call)
        except Unreachable as exc:
            unreachable = exc
        if data is None and (queued := await _queued(call, session_factory)):
            data = queued.body
    if data is None:
        if unreachable and queued is None:
            raise unreachable
        return None
    try:
        frame, at = await usable(call, data)
    except (FrameError, OtherCall) as exc:
        log.error("call object cannot be used: %s", exc)
        return None
    # Last, so that an erasure that committed during the reads above counts.
    async with session_factory() as db:
        gone = await call_removals.erased(db, [(call.org_id, call.call_ref, at)])
    return None if gone else frame


def began_at(frame: Frame) -> datetime:
    """When the frame's call began."""
    try:
        if (at := datetime.fromisoformat(frame.facts["called_at"])).tzinfo is None:
            return at
    except (KeyError, TypeError, ValueError):
        pass
    raise FrameError("malformed")


async def began(org_id: int, call_ref: str, *, session_factory: Callable = session_maker) -> datetime | None:
    """When the call began whose frame is on file, for one that has no row; None when there is none.
    Raises `Unreachable`."""
    call = CallRecord(org_id=org_id, call_ref=call_ref)
    if queued := await _queued(call, session_factory):
        data = queued.body
    elif store() is None:
        return None
    else:
        data = await _stored(call)
    if data is None:
        return None
    try:
        return began_at(await asyncio.to_thread(call_frames.unpack, data, org_id=org_id, call_ref=call_ref))
    except FrameError:
        return datetime.min.replace(year=1970)   # it is there, and that is all it can say


async def _queued(call: CallRecord, session_factory: Callable) -> call_object_jobs.Queued | None:
    async with session_factory() as db:
        return await call_object_jobs.queued(db, call.org_id, call.call_ref)


async def _stored(call: CallRecord) -> bytes | None:
    bucket = store()
    if bucket is None:
        log.error("a call object cannot be read: no bucket is configured")
        raise Unreachable
    name, clock = object_store.call_name(call.org_id, call.call_ref), asyncio.get_running_loop().time
    timeout_s = get_settings().archive_r2_read_timeout_s
    deadline = clock() + timeout_s
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            async with asyncio.timeout_at(min(deadline, clock() + timeout_s / _ATTEMPTS)):
                return await bucket.get_call(name)
        except Exception as exc:  # noqa: BLE001 - every storage failure is the same to a reader
            reason = object_store.failure_reason(exc)
        if reason not in _TRANSIENT or attempt == _ATTEMPTS:
            break
        await asyncio.sleep(timeout_s * random.uniform(0.02, 0.05))
    log.warning("call object not read: %s", reason)
    raise Unreachable


def as_result(frame: Frame) -> dict:
    """The shape of `archive.resolve_result`."""
    facts, request, answer = frame.facts, frame.request, frame.answer
    left_out = {} if request.data is not None else {
        "body_omitted": {"sha256": request.sha256, "size_bytes": request.size}}
    return {
        "stored": answer.data is not None,
        "request": {"method": facts["method"], "url": facts["url"],
                    "body_text": _text(request.data or None), **left_out},
        "response": {"status_code": facts["status_code"], "media_type": facts["media_type"],
                     "size_bytes": answer.size, "fetched_at": facts["fetched_at"],
                     "origin": "caller", "version": 1, "body_text": _text(answer.data)},
    }


def _text(data: bytes | None) -> str | None:
    try:
        return None if data is None else data.decode("utf-8")
    except UnicodeDecodeError:
        return None
