"""People opt-out, enforce mode: a people tool's 2xx answer is checked against the list before the
caller gets any byte of it. Nobody listed: unchanged. A listed person in rows of a list of people:
those rows go. Anything else: the whole answer is withheld (docs/context/architecture/suppression.md).

Where the scan runs depends on the answer's size, because a scan holds Python's interpreter lock
while it parses: a small one on the event loop, a middle one on the one scan thread, a large one in
a separate process, so the worker's other calls keep running and a scan past the time limit can be
stopped."""
from __future__ import annotations

import asyncio
import functools
import logging
import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

from ... import analytics
from ...config import get_settings
from ...domain import suppression as rules
from ...domain.catalog import store as catalog_store
from ...domain.suppression import links as result_links
from ...infra import kv
from . import suppression, suppression_rehearse, suppression_scan
from .evidence import _decompress_for_scan
from .idempotency import IDEMPOTENCY_WINDOW_S
from .settle import _PLATFORM_BODY_MAX
from .types import CallFailure

ENFORCE = "enforce"
INLINE_MAX = suppression.INLINE_SCAN_MAX
THREAD_MAX = suppression_rehearse.SCAN_MAX
HEADER = "X-Treg-Opted-Out-Rows"
EVENT = "optout_answer_enforced"
_MEDIA = ("image/", "audio/", "video/")
_POLL_S = 0.05
log = logging.getLogger("treg.suppression")

_NAMES = ("The provider's answer names a person who has asked not to have their contact details "
          "shared through treg.")
_OWN_KEY = "treg did not charge you, but this call used your own key, so your provider may have."


_CHARGED_BEFORE = ("treg did not charge you for it, but the failed attempt before it was billed and "
                   "stays charged.")


def _detail(kind: str, own_key: bool, charged_before: bool = False) -> dict:
    if kind == "opted_out_answer":
        message = (f"{_NAMES} treg withheld the whole answer. {_OWN_KEY}" if own_key else
                   f"{_NAMES} treg withheld the whole answer. {_CHARGED_BEFORE} "
                   "Do not ask another provider for the same person." if charged_before else
                   f"{_NAMES} treg withheld the whole answer and did not charge you. "
                   "Do not ask another provider for the same person.")
    elif kind == "suppression_answer_unreadable":
        mib = _PLATFORM_BODY_MAX >> 20
        reason = ("treg could not read this answer to check it against its people opt-out list: it is "
                  f"over {mib} MiB, compressed in a way treg cannot open, or not text.")
        message = (f"{reason} treg withheld it. {_OWN_KEY}" if own_key else
                   f"{reason} treg withheld it. {_CHARGED_BEFORE}" if charged_before else
                   f"{reason} treg withheld it and did not charge you.")
    else:
        reason = "treg could not finish checking this answer against its people opt-out list in time."
        message = (f"{reason} treg withheld it. {_OWN_KEY} Try again in a few seconds." if own_key else
                   f"{reason} treg withheld it. {_CHARGED_BEFORE} Try again in a few seconds."
                   if charged_before else
                   f"{reason} treg withheld it and did not charge you. Try again in a few seconds.")
    return {"error": kind, "message": message}


def charged_before(exc: CallFailure) -> CallFailure:
    """`exc`, a withheld answer on treg's key, told that an earlier attempt of the same call stays
    charged (a direct attempt the provider billed before overflow served the withheld answer)."""
    if exc.kind in REFUSALS and isinstance(exc.detail, dict):
        exc.detail = {**exc.detail, "message": _detail(exc.kind, False, charged_before=True)["message"]}
    return exc


_RESULT_NAMES = ("The result names a person who has asked not to have their contact details shared "
                 "through treg.")
JOB_PAID = "This job was charged when it started, and treg cannot undo that charge here."
JOB_SETTLED = "This job was charged when it finished, and treg cannot undo that charge here."
JOB_CHARGED = "This job was already charged, and treg cannot undo that charge here."


def for_job(exc: CallFailure, *, charged: str | None, job_call_id: str | None = None) -> CallFailure:
    """`exc`, a withheld async result on treg's key, told what became of its job: `charged` None
    when the job's hold went back (nothing charged), else `JOB_PAID`, `JOB_SETTLED` or `JOB_CHARGED`. A charged
    job cannot be refunded here (there is no refund entry); support can grant it."""
    if exc.kind not in REFUSALS or not isinstance(exc.detail, dict):
        return exc
    if exc.kind == "opted_out_answer":
        message = (f"{_RESULT_NAMES} treg withheld the whole result and did not charge you. "
                   "Do not ask another provider for the same person." if charged is None else
                   f"{_RESULT_NAMES} treg withheld it. {charged} Quote this call's id to treg support.")
    elif charged is None:
        return exc
    else:
        reason = _detail(exc.kind, False)["message"].split(" treg withheld it")[0]
        again = " Try again in a few seconds." if exc.kind == "suppression_answer_timeout" else ""
        message = f"{reason} treg withheld it. {charged} Quote this call's id to treg support.{again}"
    exc.detail = {**exc.detail, "message": message, **({"job_call_id": job_call_id} if job_call_id else {})}
    return exc


def count_job(endpoint_id: str | None, road: str, *, paid_before: bool) -> None:
    """One withheld async result: `road` is `poll`, `fetch` or `worker`; `paid_before` when the job
    was already charged, so the team paid for an answer it does not get."""
    analytics.capture(analytics.SERVER_DISTINCT_ID, "optout_answer_job",
                      {"endpoint_id": endpoint_id, "road": road, "paid_before": paid_before})


def opted_out(own_key: bool) -> CallFailure:
    return CallFailure("opted_out_answer", status_code=451, detail=_detail("opted_out_answer", own_key))


def unreadable(own_key: bool) -> CallFailure:
    return CallFailure("suppression_answer_unreadable", status_code=502,
                       detail=_detail("suppression_answer_unreadable", own_key))


def _timed_out(own_key: bool, *, failed: bool = False) -> CallFailure:
    return CallFailure("suppression_answer_timeout", status_code=503, retry_after_s=5,
                       detail=_detail("suppression_answer_timeout", own_key),
                       log_kind="suppression_answer_error" if failed else None)


REFUSALS = frozenset({"opted_out_answer", "suppression_answer_unreadable", "suppression_answer_timeout"})


class Checked(NamedTuple):
    """`body` is the answer the caller gets: the same object when nothing changed, else the cut answer,
    UTF-8 and not compressed. `removed` counts the rows (or plain-list items) taken out, `links` the
    direct result links replaced (`result_links`)."""

    body: bytes
    removed: int = 0
    shared: bool = False
    links: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.removed or self.links)


def enforce_mode() -> bool:
    """Enforce mode with the switch on: answers of people tools are checked before the caller gets them."""
    return get_settings().suppression_answer_mode == ENFORCE and suppression.enabled()


def enforcing(endpoint: dict | None) -> bool:
    """Whether this endpoint's answers are checked before the caller gets them."""
    return get_settings().suppression_answer_mode == ENFORCE and suppression.watches(endpoint)


def removed_of(raw_headers) -> int:
    """The rows an answer lost, from its `X-Treg-Opted-Out-Rows` header; 0 without one."""
    wanted = HEADER.lower().encode("latin-1")
    for name, value in raw_headers:
        if name.lower() == wanted:
            try:
                return max(0, int(value))
            except ValueError:
                return 0
    return 0


def media(content_type: str) -> bool:
    return content_type.strip().lower().startswith(_MEDIA)


def task_row(descriptor: dict | None, endpoint_id: str | None) -> dict | None:
    """The row an async task's result is checked as in enforce mode: its poll row, else its own."""
    by_id = catalog_store.load().by_id
    poll = by_id.get(((descriptor or {}).get("poll") or {}).get("endpoint") or "")
    for endpoint in (poll, by_id.get(endpoint_id or "")):
        if enforcing(endpoint):
            return endpoint
    return None


def links_open(job_endpoint_id: str | None) -> bool:
    """Whether a job's direct result links may stay: only when treg knows the job was started by a
    catalog row that is not a people row. An unknown job's links go."""
    job = catalog_store.load().by_id.get(job_endpoint_id or "")
    return job is not None and not rules.applies(job)


async def check_answer(endpoint: dict, body: bytes, *, content_type: str, content_encoding: str,
                       own_key: bool, job_endpoint_id: str | None = None) -> Checked:
    """The answer as the caller may get it, or a CallFailure: 451 `opted_out_answer` (a listed person
    who cannot be cut out), 502 `suppression_answer_unreadable`, 503 `suppression_answer_timeout`
    (the check ran past `suppression_answer_timeout_s`, or failed), 503 `suppression_unavailable`
    (the list is not trusted). Media passes unread. On a row that declares `result_links`, each
    direct result link is replaced too, unless the job is known to come from a row that is not a
    people row (`job_endpoint_id`, the row that started it)."""
    if media(content_type):
        return Checked(body)
    against = suppression.trusted_list()
    if against is None:
        suppression._note_refusal("answer_untrusted")
        raise CallFailure("suppression_unavailable", status_code=503, detail=suppression.UNAVAILABLE,
                          retry_after_s=5)
    judged = await _judge(body, content_encoding, suppression_scan.flags_of(endpoint), against, own_key)
    for rows in judged.shared_rows:
        analytics.capture(analytics.SERVER_DISTINCT_ID, "optout_shared_value",
                          {"endpoint_id": endpoint.get("id"), "rows": rows})
    if judged.result == "no_hit":
        return await _without_links(endpoint, Checked(body), None, content_encoding, job_endpoint_id)
    _count(endpoint, judged, own_key)
    if judged.result in ("too_large", "unreadable"):
        raise unreadable(own_key)
    if judged.result in ("would_cut", "would_cut_value") and judged.text is not None:
        return await _without_links(
            endpoint, Checked(judged.text.encode("utf-8"), judged.rows or judged.values, bool(judged.shared_rows)),
            judged.text, "", job_endpoint_id)
    failure = opted_out(own_key)
    failure.rule = judged.reason or judged.result
    raise failure


async def _without_links(endpoint: dict, checked: Checked, text: str | None, encoding: str,
                         job_endpoint_id: str | None) -> Checked:
    """`checked` with the row's direct result links replaced by a note."""
    rule = endpoint.get("result_links")
    if not isinstance(rule, dict) or not rule.get("paths") or links_open(job_endpoint_id):
        return checked
    if text is None:
        raw = (await asyncio.to_thread(_decompress_for_scan, checked.body, encoding)
               if suppression.compressed(encoding) else checked.body)
        text = rules.body_text(raw) if raw is not None else None
        if text is None:
            return checked
    replace = functools.partial(result_links.replace, text, list(rule["paths"]),
                                result_links.note(rule.get("read_with")))
    kept, replaced = replace() if len(text) <= INLINE_MAX else await asyncio.to_thread(replace)
    if not replaced:
        return checked
    return checked._replace(body=kept.encode("utf-8"), links=replaced)


class Stored(NamedTuple):
    """A stored answer as a reader may see it: `text` None when it is withheld, `why` then saying
    `opted_out` (it names a listed person who cannot be cut out) or `unchecked` (no check now)."""

    text: str | None
    removed: int = 0
    why: str | None = None


async def check_stored(endpoint_id: str | None, request: dict | None, status_code: int,
                       media_type: str | None, text: str | None, *,
                       job_endpoint_id: str | None = None) -> Stored:
    """An archived question and answer read back later, checked against the list as it is now: the
    request the archive kept too, since a reader sees it beside the answer. `job_endpoint_id` as in
    `check_answer`."""
    endpoint = catalog_store.load().by_id.get(endpoint_id or "")
    if text is None or not 200 <= status_code < 300 or not enforcing(endpoint):
        return Stored(text)
    try:
        if suppression.trusted_list() is None and not suppression.loaded():
            await suppression.warm()
        if request:
            sent = urlsplit(request.get("url") or "")
            await suppression.check_request(
                endpoint, suppression.query_pairs(parse_qsl(sent.query, keep_blank_values=True), sent.query),
                sent.path, (request.get("body_text") or "").encode("utf-8"), "")
        checked = await check_answer(endpoint, text.encode("utf-8"), content_type=media_type or "",
                                     content_encoding="", own_key=False, job_endpoint_id=job_endpoint_id)
    except CallFailure as exc:
        return Stored(None, why="opted_out" if exc.kind in ("opted_out", "opted_out_answer") else "unchecked")
    return Stored(checked.body.decode("utf-8") if checked.changed else text, checked.removed)


def _removed_key(call_ref: str) -> str:
    return f"treg:optout-rows:{call_ref}"


async def remember_removed(call_ref: str, removed: int) -> None:
    """Keep how many rows a stored answer lost, for its idempotent replays. Best-effort: a replay
    without it has no header for those rows."""
    await kv.store().set_text(_removed_key(call_ref), str(removed), IDEMPOTENCY_WINDOW_S)


async def removed_before(call_ref: str | None) -> int:
    if not call_ref:
        return 0
    try:
        return int(await kv.store().get_text(_removed_key(call_ref)) or 0)
    except ValueError:
        return 0


def _count(endpoint: dict, judged: suppression_scan.Judgement, own_key: bool) -> None:
    analytics.capture(analytics.SERVER_DISTINCT_ID, EVENT, {
        "endpoint_id": endpoint.get("id"), "result": judged.result, "own_key": own_key,
        **({"reason": judged.reason} if judged.reason else {}),
        **({"left_over": list(judged.left)} if judged.left else {}),
        **({"rows": judged.rows} if judged.rows else {}), **({"values": judged.values} if judged.values else {})})


async def _judge(body: bytes, encoding: str, flags: suppression_scan.Flags, against: suppression_scan.Against,
                 own_key: bool) -> suppression_scan.Judgement:
    if suppression.compressed(encoding):
        body = await asyncio.to_thread(_decompress_for_scan, body, encoding)
        if body is None:
            return suppression_scan.Judgement("unreadable")
        encoding = ""
    if len(body) > _PLATFORM_BODY_MAX:
        return suppression_scan.Judgement("too_large", answer_bytes=len(body))
    scan = functools.partial(suppression_scan.judge, body, encoding, flags, against, _PLATFORM_BODY_MAX)
    limit = get_settings().suppression_answer_timeout_s
    stop = threading.Event()
    try:
        if len(body) <= INLINE_MAX:
            return scan()
        if len(body) <= THREAD_MAX:
            return await asyncio.wait_for(suppression_rehearse.in_thread(scan), limit)
        deadline = time.monotonic() + limit
        return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
            _processes(), _in_process, body, encoding, flags, against, deadline, stop), limit)
    except TimeoutError:
        raise _timed_out(own_key) from None
    except CallFailure:
        raise
    except Exception as exc:  # noqa: BLE001 - its text may quote the answer
        log.warning("suppression answer check failed: %s", type(exc).__name__)
        raise _timed_out(own_key, failed=True) from None
    finally:
        stop.set()


_executor: ThreadPoolExecutor | None = None
_executor_size = 0
_context: multiprocessing.context.BaseContext | None = None


def _processes() -> ThreadPoolExecutor:
    """One thread per scan process, `suppression_answer_processes` of them: at most that many large
    answers are scanned at once per worker; the others wait their turn inside the time limit."""
    global _executor, _executor_size
    size = get_settings().suppression_answer_processes
    if _executor is None or _executor_size != size:
        _executor, _executor_size = ThreadPoolExecutor(max_workers=size, thread_name_prefix="suppression-answer"), size
    return _executor


def _mp() -> multiprocessing.context.BaseContext:
    """A fork server that has the scan imported: each scan starts as a fork of it, not of the server,
    which runs threads and holds connections."""
    global _context
    if _context is None:
        context = multiprocessing.get_context("forkserver")
        context.set_forkserver_preload([suppression_scan.__name__, "phonenumbers"])
        _context = context
    return _context


def _in_process(body: bytes, encoding: str, flags: suppression_scan.Flags, against: suppression_scan.Against,
                deadline: float, stop: threading.Event) -> suppression_scan.Judgement:
    """`judge` in a new process, killed at `deadline` or when `stop` is set."""
    context = _mp()
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_child, args=(send, body, encoding, flags, against, _PLATFORM_BODY_MAX),
                              name="treg-suppression-answer", daemon=True)
    started = False
    try:
        process.start()
        started = True
        send.close()
        while not receive.poll(_POLL_S):
            if stop.is_set() or time.monotonic() >= deadline:
                raise TimeoutError
        status, value = receive.recv()
    finally:
        send.close()
        receive.close()
        if started:
            if process.is_alive():
                process.kill()
            process.join()
        process.close()
    if status != "ok":
        raise RuntimeError(value)
    return value


def _child(send, body: bytes, encoding: str, flags: suppression_scan.Flags, against: suppression_scan.Against,
           max_bytes: int) -> None:
    try:
        result = ("ok", suppression_scan.judge(body, encoding, flags, against, max_bytes))
    except BaseException as exc:  # noqa: BLE001 - only its type leaves the process; its text may quote the answer
        result = ("error", type(exc).__name__)
    send.send(result)
    send.close()
