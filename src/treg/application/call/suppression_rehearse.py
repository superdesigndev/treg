"""People opt-out, rehearse mode: on a sample of people tools' answers, pretend that one person in the
answer is listed, try the row rule in the background, and count what would happen
(docs/context/architecture/suppression.md)."""
from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

from ... import analytics
from ...config import get_settings
from ...domain import suppression as rules
from ...domain.catalog import store as catalog_store
from ...domain.suppression import answers
from ..phone_keys import keys_of_digits
from . import suppression
from .evidence import _decompress_for_scan
from .resolve import QueryValues
from .settle import _PLATFORM_BODY_MAX
from .types import UpstreamResponse

SCAN_MAX = 1024 * 1024
TASK = "suppression-rehearse"
_MEDIA = (b"image/", b"audio/", b"video/")
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=TASK)
_scans: set[asyncio.Task] = set()
log = logging.getLogger("treg.suppression")


class Answered(NamedTuple):
    """The provider's answer to one call as the caller receives it; `body` is None when it was not
    held whole (streamed, or relayed from disk)."""

    endpoint_id: str | None
    url: str
    method: str
    query: QueryValues
    body: bytes | None


def sample(answered: Answered | None, response: UpstreamResponse) -> None:
    """Start one rehearsal in the background when this answer is picked. Returns at once and never
    raises."""
    settings = get_settings()
    if (settings.suppression_answer_mode != "rehearse" or answered is None
            or not 200 <= response.status < 300
            or random.random() * 100 >= settings.suppression_rehearse_percent):
        return
    try:
        endpoint = (catalog_store.load().by_id.get(answered.endpoint_id or "")
                    or suppression.endpoint_for_upstream(answered.url, answered.method, answered.query))
        if endpoint is None or not rules.applies(endpoint):
            return
        headers = {name.lower(): value for name, value in response.raw_headers}
        if headers.get(b"content-type", b"").strip().lower().startswith(_MEDIA):
            return
        encoding = headers.get(b"content-encoding", b"").decode("latin-1")
        body = answered.body
        if body is None and (response.status == 204 or headers.get(b"content-length") == b"0"):
            body = b""
        if body is None:
            _count(endpoint, {"result": "not_whole",
                              "over_limit": _over_limit(headers.get(b"content-length"), encoding)})
        elif len(body) > SCAN_MAX:
            _count(endpoint, {"result": "too_large", "answer_bytes": len(body)})
        elif _scans:
            _count(endpoint, {"result": "skipped", "answer_bytes": len(body)})
        else:
            task = asyncio.get_running_loop().create_task(
                _rehearse(endpoint, body, encoding), name=TASK, context=contextvars.Context())
            _scans.add(task)
            task.add_done_callback(_scans.discard)
    except Exception as exc:  # noqa: BLE001 - a rehearsal never reaches a call, and its error may quote the answer
        log.warning("suppression rehearse failed: %s", type(exc).__name__)


async def _rehearse(endpoint: dict, body: bytes, encoding: str) -> None:
    started = time.monotonic()
    try:
        found = await asyncio.get_running_loop().run_in_executor(_pool, functools.partial(
            rehearse, body, encoding, suppression.slug_fields(endpoint),
            phone_tool=".phone" in str(endpoint.get("capability") or ""),
            plain_lists=suppression.looks_up_companies(endpoint)))
    except Exception as exc:  # noqa: BLE001 - its text may quote the answer
        log.warning("suppression rehearse failed: %s", type(exc).__name__)
        found = {"result": "error"}
    _count(endpoint, {"answer_bytes": len(body), "ms": round((time.monotonic() - started) * 1000)} | found)


def rehearse(body: bytes, encoding: str, slug_fields: frozenset[str], *, phone_tool: bool = False,
             plain_lists: bool = False) -> dict:
    """What removing one person, picked at random, would do to this answer, and the CPU time of this
    thread it took. Counts only."""
    started = time.thread_time()
    found = _scan(body, encoding, slug_fields, phone_tool, plain_lists)
    return found | {"cpu_ms": round((time.thread_time() - started) * 1000)}


def _scan(body: bytes, encoding: str, slug_fields: frozenset[str], phone_tool: bool, plain_lists: bool) -> dict:
    raw = _decompress_for_scan(body, encoding)
    if raw is not None and len(raw) > SCAN_MAX:
        return {"result": "too_large", "answer_bytes": len(raw)}
    text = rules.body_text(raw) if raw is not None else None
    if text is None:
        return {"result": "unreadable"}
    skipped = {} if phone_tool else {
        "skipped_phones": dict(answers.skipped_phones(text, lambda digits: bool(keys_of_digits(digits))))}
    listed = _pick(answers.sure_identifiers(text, slug_fields, own_only=True))
    if not listed:
        return {"result": "no_identifier", **skipped}
    removal = answers.remove(text, slug_fields, lambda *found: found in listed, keys_of_digits,
                             phone_tool=phone_tool, plain_lists=plain_lists)
    if removal.values:
        return {"result": "would_cut_value", "values": removal.values, **skipped}
    if removal.text is not None:
        return {"result": "would_cut", "rows": removal.rows, "skipped_shared": removal.skipped, **skipped}
    left = {"left_over": list(removal.left), "skipped_shared": removal.skipped} if removal.left else {}
    return {"result": "would_withhold", "reason": removal.reason, **left, **skipped}


def _pick(found: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """One identifier at random, under every key staff add would list it by. A phone inside a longer one
    is another reading of it; one valid nowhere is listed as it was read."""
    if not found:
        return set()
    kind, norm = random.choice(sorted(found))
    if kind != "phone":
        return {(kind, norm)}
    norm = max((other for k, other in found if k == kind and norm in other), key=len)
    return {(kind, key) for key in keys_of_digits(norm) or {norm}}


def _over_limit(content_length: bytes | None, encoding: str) -> str:
    if suppression.compressed(encoding):
        return "unknown"
    try:
        return "yes" if int(content_length or b"") > _PLATFORM_BODY_MAX else "no"
    except ValueError:
        return "unknown"


def _count(endpoint: dict, found: dict) -> None:
    analytics.capture(analytics.SERVER_DISTINCT_ID, "optout_answer_rehearsed", {
        "endpoint_id": endpoint.get("id"), **found,
        "sample_percent": get_settings().suppression_rehearse_percent})

