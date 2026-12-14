"""People opt-out, observe mode: every people tool's answer treg holds whole is checked against the
real list in the background, and what enforce would do to it is counted. Nothing reaches a caller
(docs/context/architecture/suppression.md)."""
from __future__ import annotations

import functools
import logging
import threading
import time
from collections.abc import AsyncIterator

from ... import analytics
from ...config import get_settings
from ...domain import suppression as rules
from . import suppression, suppression_scan
from .settle import _PLATFORM_BODY_MAX
from .suppression_rehearse import SCAN_MAX, Against, Answered, busy, held, in_thread, start
from .types import UpstreamResponse

TASK = "suppression-observe"
EVENT = "optout_answer_observed"
SHARED_ROWS = suppression_scan.SHARED_ROWS
FLUSH_S = 60.0
_ONE_BY_ONE = frozenset({"would_cut", "would_cut_value", "would_withhold", "would_pass", "error"})
log = logging.getLogger("treg.suppression")


def observe(answered: Answered | None, response: UpstreamResponse) -> None:
    """Start one observation in the background. Returns at once and never raises."""
    if get_settings().suppression_answer_mode != "observe":
        return
    try:
        answer = held(answered, response)
        if answer is None:
            return
        endpoint, body, encoding = answer.endpoint, answer.body, answer.encoding
        against = suppression.trusted_list()
        if body is None:
            response.body_stream = _measured(response.body_stream, endpoint)
        elif against is None:
            _count(endpoint, {"result": "skipped", "reason": "no_list" if suppression.enabled() else "off",
                              "answer_bytes": len(body)})
        elif len(body) > SCAN_MAX:
            _count(endpoint, {"result": "too_large", "answer_bytes": len(body)})
        elif busy():
            _count(endpoint, {"result": "skipped", "reason": "busy", "answer_bytes": len(body)})
        else:
            start(_observe(endpoint, body, encoding, against), TASK)
    except Exception as exc:  # noqa: BLE001 - an observation never reaches a call, and its error may quote the answer
        log.warning("suppression observe failed: %s", type(exc).__name__)


async def _measured(chunks: AsyncIterator[bytes], endpoint: dict) -> AsyncIterator[bytes]:
    """The streamed answer, unchanged, counted as it passes: its bytes as they come over the wire (what
    enforce would have to hold), and the time spent waiting for the provider after its first chunk (how
    much longer the caller would wait for the first byte). The time a chunk spends going to the caller
    is not counted: enforce would not wait for it. Counted once, when the stream ends or is cut short."""
    size, waited, completed = 0, None, False
    upstream = chunks.__aiter__()
    try:
        while True:
            asked = time.monotonic()
            try:
                chunk = await upstream.__anext__()
            except StopAsyncIteration:
                break
            finally:
                if waited is not None:
                    waited += time.monotonic() - asked
            if waited is None:
                waited = 0.0
            size += len(chunk)
            yield chunk
        completed = True
    finally:
        try:
            _count(endpoint, {"result": "not_whole", **({} if completed else {"reason": "cut_short"}),
                              "over_limit": "yes" if size > _PLATFORM_BODY_MAX else "no",
                              "answer_bytes": size, "hold_ms": round((waited or 0.0) * 1000, 2)})
        except Exception as exc:  # noqa: BLE001 - a count never reaches the caller's stream
            log.warning("suppression observe failed: %s", type(exc).__name__)


async def _observe(endpoint: dict, body: bytes, encoding: str, against: Against) -> None:
    try:
        found = await in_thread(functools.partial(
            check, body, encoding, suppression.slug_fields(endpoint), against,
            phone_tool=".phone" in str(endpoint.get("capability") or ""),
            plain_lists=suppression.looks_up_companies(endpoint), linkedin_tool=rules.linkedin_tool(endpoint)))
    except Exception as exc:  # noqa: BLE001 - its text may quote the answer
        log.warning("suppression observe failed: %s", type(exc).__name__)
        found = {"result": "error"}
    for rows in found.pop("shared_rows", ()):
        analytics.capture(analytics.SERVER_DISTINCT_ID, "optout_shared_value",
                          {"endpoint_id": endpoint.get("id"), "rows": rows})
    _count(endpoint, {"answer_bytes": len(body)} | found)


def check(body: bytes, encoding: str, slug_fields: frozenset[str], against: Against, *,
          phone_tool: bool = False, plain_lists: bool = False, linkedin_tool: bool = False) -> dict:
    """What enforce would do to this answer under the list `against`, with the CPU time of this thread
    it took, and `shared_rows`: for each listed value in more than `SHARED_ROWS` rows, how many.
    Counts and booleans only."""
    started = time.thread_time()
    found = _counts(suppression_scan.judge(
        body, encoding, suppression_scan.Flags(slug_fields, phone_tool, plain_lists, linkedin_tool),
        against, SCAN_MAX))
    return found | {"cpu_ms": round((time.thread_time() - started) * 1000, 2)}


def _counts(judged: suppression_scan.Judgement) -> dict:
    if judged.result in ("too_large", "unreadable"):
        return {"result": judged.result, **({"answer_bytes": judged.answer_bytes} if judged.answer_bytes else {})}
    timed = {"prefilter_ms": judged.prefilter_ms}
    if judged.result == "no_hit":
        return {"result": "no_hit"} | timed
    timed["shared_rows"] = list(judged.shared_rows)
    if judged.result == "would_cut_value":
        return {"result": "would_cut_value", "values": judged.values} | timed
    if judged.result == "would_withhold":
        left = {"left_over": list(judged.left)} if judged.left else {}
        return {"result": "would_withhold", "reason": judged.reason, **left} | timed
    if judged.result == "would_cut":
        return {"result": "would_cut", "rows": judged.rows} | timed
    return {"result": "would_pass"} | timed


class _Tally:
    """The common results of one minute, per endpoint, sent as one event each: `count` answers, the
    sums of their sizes, prefilter, CPU and hold times, and the largest size, CPU and hold time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since = time.monotonic()
        self._sums: dict[tuple, dict] = {}

    def add(self, endpoint_id: str | None, found: dict) -> list[dict]:
        key = (endpoint_id, found["result"], found.get("reason"), found.get("over_limit"))
        with self._lock:
            sums = self._sums.setdefault(key, {"count": 0, "answer_bytes": 0, "answer_bytes_max": 0,
                                               "prefilter_ms": 0.0, "cpu_ms": 0.0, "cpu_ms_max": 0.0,
                                               "hold_ms": 0.0, "hold_ms_max": 0.0})
            sums["count"] += 1
            for name in ("answer_bytes", "prefilter_ms", "cpu_ms", "hold_ms"):
                sums[name] += found.get(name, 0)
            for name in ("answer_bytes", "cpu_ms", "hold_ms"):
                sums[f"{name}_max"] = max(sums[f"{name}_max"], found.get(name, 0))
            if time.monotonic() - self._since < FLUSH_S:
                return []
            due, self._sums, self._since = self._sums, {}, time.monotonic()
        return [{"endpoint_id": endpoint_id, "result": result,
                 **({"reason": reason} if reason else {}), **({"over_limit": over} if over else {}),
                 **{name: round(value, 2) if isinstance(value, float) else value for name, value in sums.items()}}
                for (endpoint_id, result, reason, over), sums in due.items()]


_tally = _Tally()


def _count(endpoint: dict, found: dict) -> None:
    if found["result"] in _ONE_BY_ONE:
        due = [{"endpoint_id": endpoint.get("id"), "count": 1, **found}]
    else:
        due = _tally.add(endpoint.get("id"), found)
    for props in due:
        analytics.capture(analytics.SERVER_DISTINCT_ID, EVENT, props)
