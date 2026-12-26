"""People opt-out, rehearse mode: on a sample of people tools' answers, check the answer against the
real list (the prefilter), pretend that one person in the answer is listed, try the row rule in the
background, and count what would happen (docs/context/architecture/suppression.md)."""
from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Awaitable, Callable, Coroutine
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
Against = tuple[bytes, frozenset[tuple[str, str]]]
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


class Held(NamedTuple):
    """A people tool's 2xx answer that is not media: `body` is None when treg did not hold it whole."""

    endpoint: dict
    body: bytes | None
    encoding: str
    content_length: bytes | None


def held(answered: Answered | None, response: UpstreamResponse) -> Held | None:
    """The answer when it is one a scan may read: a 2xx answer of a people tool that is not media."""
    if answered is None or not 200 <= response.status < 300:
        return None
    endpoint = (catalog_store.load().by_id.get(answered.endpoint_id or "")
                or suppression.endpoint_for_upstream(answered.url, answered.method, answered.query))
    if endpoint is None or not rules.applies(endpoint):
        return None
    headers = {name.lower(): value for name, value in response.raw_headers}
    if headers.get(b"content-type", b"").strip().lower().startswith(_MEDIA):
        return None
    body = answered.body
    if body is None and (response.status == 204 or headers.get(b"content-length") == b"0"):
        body = b""
    return Held(endpoint, body, headers.get(b"content-encoding", b"").decode("latin-1"),
                headers.get(b"content-length"))


def busy() -> bool:
    """Whether a scan is running in this process; one runs at a time, rehearsed or observed."""
    return bool(_scans)


def start(scan: Coroutine[None, None, None], name: str) -> None:
    """Run `scan` in the background with an empty context, so it keeps no reference to the call's
    opened credentials."""
    task = asyncio.get_running_loop().create_task(scan, name=name, context=contextvars.Context())
    _scans.add(task)
    task.add_done_callback(_scans.discard)


def in_thread(fn: Callable[[], dict]) -> Awaitable[dict]:
    """`fn` on the one scan thread: a scan holds Python's interpreter lock while it parses."""
    return asyncio.get_running_loop().run_in_executor(_pool, fn)


def sample(answered: Answered | None, response: UpstreamResponse) -> None:
    """Start one rehearsal in the background when this answer is picked. Returns at once and never
    raises."""
    settings = get_settings()
    if (settings.suppression_answer_mode != "rehearse" or answered is None
            or not 200 <= response.status < 300
            or random.random() * 100 >= settings.suppression_rehearse_percent):
        return
    try:
        answer = held(answered, response)
        if answer is None:
            return
        endpoint, body, encoding = answer.endpoint, answer.body, answer.encoding
        if body is None:
            _count(endpoint, {"result": "not_whole", "over_limit": over_limit(answer.content_length, encoding)})
        elif len(body) > SCAN_MAX:
            _count(endpoint, {"result": "too_large", "answer_bytes": len(body)})
        elif busy():
            _count(endpoint, {"result": "skipped", "answer_bytes": len(body)})
        else:
            start(_rehearse(endpoint, body, encoding), TASK)
    except Exception as exc:  # noqa: BLE001 - a rehearsal never reaches a call, and its error may quote the answer
        log.warning("suppression rehearse failed: %s", type(exc).__name__)


async def _rehearse(endpoint: dict, body: bytes, encoding: str) -> None:
    started = time.monotonic()
    try:
        found = await in_thread(functools.partial(
            rehearse, body, encoding, suppression.slug_fields(endpoint),
            phone_tool=".phone" in str(endpoint.get("capability") or ""),
            plain_lists=suppression.looks_up_companies(endpoint), against=suppression.trusted_list(),
            linkedin_tool=rules.linkedin_tool(endpoint)))
    except Exception as exc:  # noqa: BLE001 - its text may quote the answer
        log.warning("suppression rehearse failed: %s", type(exc).__name__)
        found = {"result": "error"}
    _count(endpoint, {"answer_bytes": len(body), "ms": round((time.monotonic() - started) * 1000)} | found)


def rehearse(body: bytes, encoding: str, slug_fields: frozenset[str], *, phone_tool: bool = False,
             plain_lists: bool = False, against: Against | None = None, linkedin_tool: bool = False) -> dict:
    """Whether the answer names anyone on the list `against` (the key and the digests), and what
    removing one person, picked at random, would do to it, with the CPU time of this thread it took.
    Counts and booleans only."""
    started = time.thread_time()
    found = _scan(body, encoding, slug_fields, phone_tool, plain_lists, against, linkedin_tool)
    return found | {"cpu_ms": round((time.thread_time() - started) * 1000)}


def _scan(body: bytes, encoding: str, slug_fields: frozenset[str], phone_tool: bool, plain_lists: bool,
          against: Against | None, linkedin_tool: bool) -> dict:
    raw = _decompress_for_scan(body, encoding)
    if raw is not None and len(raw) > SCAN_MAX:
        return {"result": "too_large", "answer_bytes": len(raw)}
    text = rules.body_text(raw) if raw is not None else None
    if text is None:
        return {"result": "unreadable"}
    return (prefilter(text, slug_fields, phone_tool, against, linkedin_tool)
            | _row_rule(text, slug_fields, phone_tool, plain_lists, linkedin_tool))


def prefilter(text: str, slug_fields: frozenset[str], phone_tool: bool, against: Against | None,
              linkedin_tool: bool = False) -> dict:
    """The fast pass enforce runs before the row rule: every identifier the row rule can ask about,
    a phone also under each of its keys, looked up until the first one listed. No hit means the row
    rule would be skipped."""
    if against is None:
        return {"prefilter_state": "no_list"}
    started = time.perf_counter()
    k, digests = against
    values, hit = 0, False
    for kind, norm in answers.identifiers(text, slug_fields, phone_tool=phone_tool, linkedin_tool=linkedin_tool):
        for one in ({norm} | keys_of_digits(norm)) if kind == "phone" else (norm,):
            values += 1
            if suppression.is_listed(k, digests, kind, one):
                hit = True
                break
        if hit:
            break
    return {"prefilter_state": "ok", "prefilter_hit": hit, "prefilter_values": values,
            "prefilter_ms": round((time.perf_counter() - started) * 1000, 2)}


def _row_rule(text: str, slug_fields: frozenset[str], phone_tool: bool, plain_lists: bool,
              linkedin_tool: bool) -> dict:
    skipped = {} if phone_tool else {
        "skipped_phones": dict(answers.skipped_phones(text, lambda digits: bool(keys_of_digits(digits))))}
    listed = _pick(answers.sure_identifiers(text, slug_fields, own_only=True, linkedin_tool=linkedin_tool))
    if not listed:
        return {"result": "no_identifier", **skipped}
    removal = answers.remove(text, slug_fields, lambda *found: found in listed, keys_of_digits,
                             phone_tool=phone_tool, plain_lists=plain_lists, linkedin_tool=linkedin_tool)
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


def over_limit(content_length: bytes | None, encoding: str) -> str:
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

