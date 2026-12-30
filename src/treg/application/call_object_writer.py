"""Keep an archived call as one object of its own (docs/context/architecture/archive.md, "Call
objects"): which endpoints' calls, and the way of each frame from the request to the bucket."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .. import archive, call_frames
from ..call_frames import Body, Frame, FrameError
from ..config import get_settings
from ..domain.catalog import store as catalog_store
from ..domain.governance import call_object_jobs, call_removals
from ..infra import object_store
from ..infra.db import background_session_maker
from ..infra.structured_logging import get_logger
from ..timeutil import utcnow_naive
from . import call_objects

log = logging.getLogger("treg.call_objects")
counts_log = get_logger("treg.call_object_counts")

TEXT_BYTES = 8 * 1024
# What may wait in this process. Past either, a call is not kept.
MAX_WAITING = 512
MAX_WAITING_BYTES = 128 * 1024 * 1024
_OVERHEAD_BYTES = 4 * 1024      # of one waiting call, beside its bodies
UPLOADS_AT_ONCE = 8
MAX_WRITES = 1                  # `BACKGROUND_CONSUMERS` holds one slot for it
_ATTEMPTS, _ATTEMPT_S = 2, 4.0
# Together well below `call_objects.UPLOADED_WITHIN` and `call_object_jobs.DELETE_AGAIN_AFTER`.
_WAIT_S = 60.0                  # for a place to upload
_HAND_OVER_S = 30.0             # for the database, the wait for a turn included
PAUSE_AFTER, PAUSE_S = 5, 30.0
# How often the queue's size is asked for: after either, so each process can pass the limit by these bytes at most.
_LOOK_EVERY_S, _LOOK_EVERY_BYTES = 30.0, 64 * 1024 * 1024
_DRAIN_UPLOADS_S, _DRAIN_REST_S = 3.0, 5.0     # a stopping process has other drains to do after this one
_LAST_TRY_S = 1.0               # for the uploads under way when the first of these ends
_CHECKED_AT_ONCE = 500
_COUNTS_EVERY_S = 60.0
_NO_SECOND_TRY = {"conflict", "too_large", "permission_denied", "store_unavailable"}


def _entries() -> set[str]:
    return {value.strip() for value in get_settings().call_store_endpoints.split(",") if value.strip()}


def _chosen(entries: set[str], endpoint_id: str) -> bool:
    capability = str((catalog_store.load().by_id.get(endpoint_id) or {}).get("capability") or "")
    return archive.listed(entries, endpoint_id, capability) and not archive.endpoint_served(endpoint_id, capability)


def selected(endpoint_id: str) -> bool:
    """Whether a call to this endpoint is kept as an object. Ask once per call."""
    entries = _entries()
    return bool(entries) and archive.recording() and _chosen(entries, endpoint_id)


def validate_configuration() -> None:
    """Startup check. The log says how many endpoints the setting reaches, since a serving allowlist of
    `*` leaves none and an unknown id matches nothing."""
    entries, settings = _entries(), get_settings()
    if not entries:
        return
    if not object_store.configured(settings):
        raise RuntimeError("TREG_CALL_STORE_ENDPOINTS is set but the archive object store "
                           "(TREG_ARCHIVE_OBJECT_STORE_*) is not configured")
    if settings.old_calls_url and not settings.old_calls_request_text:
        raise RuntimeError("TREG_CALL_STORE_ENDPOINTS needs TREG_OLD_CALLS_REQUEST_TEXT where old calls are read "
                           "from ClickHouse: without it the result of an old call cannot be found")
    reached = sum(selected(endpoint_id) for endpoint_id in catalog_store.load().by_id)
    log.log(logging.INFO if reached else logging.WARNING,
            "calls of %d endpoint(s) are kept as objects: TREG_CALL_STORE_ENDPOINTS names %d, less those that "
            "TREG_ARCHIVE_SERVE_ENDPOINTS serves; the archive's mode is %s", reached, len(entries), archive.mode())


def request_text(url: str, body: bytes) -> str:
    """`CallRecord.request_text`: the query and the body, cut to `TEXT_BYTES`."""
    query, head = url.partition("?")[2], body[:4 * TEXT_BYTES]
    text = "\n".join(part for part in (query, head.decode("utf-8", "replace")) if part)
    data = text.replace("\0", "").encode("utf-8", "replace")
    if len(head) == len(body) and len(data) <= TEXT_BYTES:
        return data.decode()
    return data[:TEXT_BYTES - len(call_objects.CUT)].decode("utf-8", "ignore") + call_objects.CUT


@dataclass(frozen=True)
class Call:
    org_id: int
    call_ref: str
    called_at: datetime
    facts: dict
    request: bytes
    answer: bytes
    keep_answer: bool

    @property
    def name(self) -> str:
        return object_store.call_name(self.org_id, self.call_ref)

    @property
    def size(self) -> int:
        return len(self.request) + len(self.answer) + _OVERHEAD_BYTES

    def packed(self) -> bytes:
        request = Body.kept if len(self.request) <= call_frames.MAX_REQUEST_BYTES else Body.omitted
        answer = Body.kept if self.keep_answer else Body.omitted
        return call_frames.pack(Frame(self.org_id, self.call_ref, self.facts, request(self.request), answer(self.answer)))


class _Pause:
    """After `PAUSE_AFTER` failed uploads in a row nothing is uploaded for `PAUSE_S`; then one upload tries.
    Only an upload that was really tried moves it, never one that was skipped."""

    def __init__(self):
        self.failed, self.until, self.trying = 0, None, False

    def on(self) -> bool:
        return self.until is not None and time.monotonic() < self.until

    def enter(self) -> str:
        if self.until is None:
            return "upload"
        if self.trying or self.on():
            return "skip"
        self.trying = True
        return "try"

    def worked(self) -> None:
        self.__init__()

    def broke(self, entered: str) -> None:
        self.failed += 1
        if entered == "try" or (self.until is None and self.failed >= PAUSE_AFTER):
            self.until, self.trying = time.monotonic() + PAUSE_S, False


class _Room:
    """Whether the queue takes another frame, by a look now and then. While it is full only time brings the next look."""

    def __init__(self):
        self.full, self.look_at, self.written = False, 0.0, 0

    def known_full(self) -> bool:
        return self.full and time.monotonic() < self.look_at

    async def takes(self, db, size: int) -> bool:
        if time.monotonic() >= self.look_at or self.written >= _LOOK_EVERY_BYTES:
            limit = get_settings().call_store_queue_max_bytes
            full = await call_object_jobs.holds_more_than(db, limit)
            if full and not self.full:
                log.error("callobjectpending holds more than %d bytes: calls whose upload fails are not kept", limit)
            self.full, self.look_at, self.written = full, time.monotonic() + _LOOK_EVERY_S, 0
        if not self.full:
            self.written += size
        return not self.full


# Labels are bounded: none names a call, a team or an endpoint.
outcomes: Counter[str] = Counter()
failures: Counter[str] = Counter()
_upload_ms = {"n": 0, "sum": 0.0, "max": 0.0}
_pause = _Pause()
_room = _Room()
_pending: set[asyncio.Task] = set()
_waiting = _waiting_bytes = 0
_landed: list[tuple[int, str, datetime]] = []
_closing = False
_tries: set[asyncio.Timeout] = set()
_gates: tuple | None = None
_counts_task: asyncio.Task | None = None


def _gate(which: str) -> asyncio.Semaphore:
    """The places to upload, or the one turn at the database, of the running loop."""
    global _gates
    loop = asyncio.get_running_loop()
    if _gates is None or _gates[0] is not loop:
        _gates = loop, {"upload": asyncio.Semaphore(UPLOADS_AT_ONCE), "database": asyncio.Semaphore(MAX_WRITES)}
    return _gates[1][which]


def record(*, org_id: int, call_ref: str, called_at: datetime, endpoint_id: str, key_hash: str, method: str,
           url: str, status_code: int, media_type: str, request: bytes, answer: bytes) -> str | None:
    """Take over one call and return at once -> its row's `request_text`, or None when it is not kept.
    Never raises. The row must be written with that text: nothing else leads to the object."""
    global _waiting, _waiting_bytes
    try:
        call = Call(org_id, call_ref, called_at, {
            "called_at": called_at.isoformat(), "endpoint_id": endpoint_id, "key_hash": key_hash, "method": method,
            "url": url, "status_code": status_code, "media_type": media_type,
            "fetched_at": utcnow_naive().isoformat()}, request, answer,
            len(answer) <= call_frames.MAX_ANSWER_BYTES and archive.keeps_body(endpoint_id, answer))
        size, _ = call.size, call.name
        if _waiting >= MAX_WAITING or _waiting_bytes + size > MAX_WAITING_BYTES:
            outcomes["shed"] += 1
            return None
        text = request_text(url, request)
        _start(_keep(call), done=lambda: _release(size))
    except Exception as exc:  # noqa: BLE001 - the caller has their answer
        outcomes["refused"] += 1
        log.error("a call is not kept: %s", type(exc).__name__)
        return None
    _waiting, _waiting_bytes = _waiting + 1, _waiting_bytes + size
    _arm_counts()
    return text


def _release(size: int) -> None:
    global _waiting, _waiting_bytes
    _waiting, _waiting_bytes = _waiting - 1, _waiting_bytes - size


def _start(step, *, done: Callable[[], None] = lambda: None) -> None:
    task = asyncio.create_task(step)
    _pending.add(task)

    def finished(task: asyncio.Task) -> None:
        _pending.discard(task)
        done()
    task.add_done_callback(finished)


async def _keep(call: Call) -> None:
    outcome = "lost"
    try:
        if await _uploaded(call):
            outcome = "uploaded"
            _check_later(call)
        else:
            outcome = await _handed_over(call)
    except Exception as exc:  # noqa: BLE001 - the last resort failed; only its kind may be logged
        log.error("a call object is lost: %s", exc.reason if isinstance(exc, FrameError) else type(exc).__name__)
    finally:
        outcomes[outcome] += 1


async def _uploaded(call: Call) -> bool:
    gate = _gate("upload")
    try:
        async with asyncio.timeout(_WAIT_S):
            await gate.acquire()
    except TimeoutError:
        failures["no_place"] += 1
        return False
    try:
        if _closing or (entered := _pause.enter()) == "skip":
            failures["closing" if _closing else "paused"] += 1
            return False
        reason = "cancelled"
        try:
            reason = await _upload(call.name, await asyncio.to_thread(call.packed))
        finally:
            # A conflict is an answer: that call is odd, not storage.
            if reason in (None, "conflict"):
                _pause.worked()
            else:
                _pause.broke(entered)
        if reason is not None:
            failures[reason] += 1
        return reason is None
    finally:
        gate.release()


async def _upload(name: str, data: bytes) -> str | None:
    """-> None, or why the bytes are not known to be stored."""
    reason, began = "store_unavailable", time.monotonic()
    for _ in range(_ATTEMPTS):
        try:
            if (bucket := call_objects.store(timeout_s=_ATTEMPT_S)) is None:
                break
            async with asyncio.timeout(_ATTEMPT_S) as limit:
                _tries.add(limit)
                try:
                    await bucket.create_call(name, data)
                finally:
                    _tries.discard(limit)
            reason = None
            break
        except Exception as exc:  # noqa: BLE001 - every failure ends in the queue
            reason = object_store.failure_reason(exc)
        if _closing or reason in _NO_SECOND_TRY:
            break
    took = (time.monotonic() - began) * 1000
    _upload_ms.update(n=_upload_ms["n"] + 1, sum=_upload_ms["sum"] + took, max=max(_upload_ms["max"], took))
    return reason


async def _handed_over(call: Call) -> str:
    """Leave the frame to `treg-worker archive call-objects`."""
    async with asyncio.timeout(_HAND_OVER_S), _gate("database"):
        if _room.known_full():
            return "no_room"
        data = await asyncio.to_thread(call.packed)
        async with background_session_maker() as db:
            if await call_removals.erased(db, [(call.org_id, call.call_ref, call.called_at)]):
                await _delete(db, call.org_id, [call.call_ref])
                await db.commit()
                return "erased"
            if not await _room.takes(db, len(data)):
                return "no_room"
            state = await call_object_jobs.queue_put(
                db, org_id=call.org_id, call_ref=call.call_ref, body=data, called_at=call.called_at)
            await db.commit()
    return "erased" if state == "deleting" else state


async def _delete(db, org_id: int, call_refs: list[str]) -> None:
    await call_object_jobs.queue_deletes(db, org_id=org_id, call_refs=call_refs,
                                         again_at=utcnow_naive() + call_object_jobs.DELETE_AGAIN_AFTER)


def _check_later(call: Call) -> None:
    _landed.append((call.org_id, call.call_ref, call.called_at))
    if len(_landed) == 1:
        _start(_check_landed())


async def _check_landed() -> None:
    """Delete what was uploaded of calls that an erasure reached meanwhile."""
    while _landed:
        try:
            async with asyncio.timeout(_HAND_OVER_S), _gate("database"), background_session_maker() as db:
                calls = _landed[:_CHECKED_AT_ONCE]
                erased = await call_removals.erased(db, calls)
                for org_id in sorted({org_id for org_id, _ in erased}):
                    await _delete(db, org_id, [ref for org, ref in erased if org == org_id])
                await db.commit()
            outcomes["erased_after"] += len(erased)
        except Exception as exc:  # noqa: BLE001 - an erasure deletes twice on its own, so this is not the only guard
            calls = list(_landed)
            outcomes["unchecked"] += len(calls)
            log.error("%d call objects not checked against erasures: %s", len(calls), type(exc).__name__)
        del _landed[:len(calls)]


def counts() -> dict:
    """What this process did since it started, and what it holds."""
    n = _upload_ms["n"]
    return {"outcomes": dict(outcomes), "failures": dict(failures), "uploads": n,
            "upload_ms_mean": round(_upload_ms["sum"] / n, 1) if n else None, "upload_ms_max": round(_upload_ms["max"], 1),
            "waiting": _waiting, "waiting_bytes": _waiting_bytes, "paused": _pause.on()}


def _arm_counts() -> None:
    global _counts_task
    if _counts_task is None or _counts_task.done() or _counts_task.get_loop() is not asyncio.get_running_loop():
        _counts_task = asyncio.create_task(_write_counts())


async def _write_counts() -> None:
    """One line per minute while there is something new."""
    before = None
    while (now := counts()) != before:
        before = now
        await asyncio.sleep(_COUNTS_EVERY_S)
        _write_line()


def _write_line() -> None:
    counts_log.info("call_objects %s", json.dumps(counts(), separators=(",", ":"), sort_keys=True))


async def drain() -> None:
    """Upload what waits, then hand the rest to the queue, within `_DRAIN_UPLOADS_S` + `_DRAIN_REST_S`."""
    global _closing, _counts_task
    task, _counts_task = _counts_task, None
    if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
        task.cancel()
    began = bool(_pending)
    try:
        for budget_s in (_DRAIN_UPLOADS_S, _DRAIN_REST_S):
            deadline = time.monotonic() + budget_s
            while _pending and (left_s := deadline - time.monotonic()) > 0:
                done, _ = await asyncio.wait(set(_pending), timeout=left_s)
                _pending.difference_update(done)
            if not _closing:
                _closing, end = True, asyncio.get_running_loop().time() + _LAST_TRY_S
                for limit in _tries:
                    if not limit.expired():         # else asyncio refuses the new time
                        limit.reschedule(min(limit.when(), end))
        left = list(_pending)
        for one in left:
            one.cancel()
        await asyncio.gather(*left, return_exceptions=True)
        _pending.difference_update(left)
    finally:
        _closing = False
        _landed.clear()
    if began or task is not None:
        _write_line()
