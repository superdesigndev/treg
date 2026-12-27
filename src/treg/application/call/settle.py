"""Settlement, response buffering, and completion helpers for proxied calls."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.exc import DBAPIError

from ... import adsconv, archive
from ...config import get_settings
from ...domain.capacity import events as capacity_events
from ...domain.capacity import marks as capacity_marks
from ...domain.capacity import signatures as capacity_signatures
from ...domain.capacity.view import view as capacity_view
from ...domain import money as ledger
from ...domain.asynctasks import answered_on_submission, json_path
from ...domain.money import settlement as settlement_basis
from ...domain.catalog import store as catalog_store
from ...infra.db import DB_BUSY_ERRORS, is_db_busy, session_maker
from ...infra import money_admission
from ...infra.money_session import ONE_STATEMENT_LIMIT_S, money_session
from ...infra.money_timing import observe_money
from ...infra.money_trace import mark_money, money_stage
from ...models import Org
from ...timeutil import utcnow_naive as _utcnow_naive
from .idempotency import _release_idempotent_claim
from . import allowance as allowance_runtime
from . import cost as call_cost
from . import keyslots, trial
from .resolve import MarketplaceCall
from .types import GatewayFailed, UpstreamResponse


# 4xx statuses that mean "the provider did not serve this, and it is NOT the caller's input" — our
# credential was rejected, exhausted, throttled, or the request timed out. The provider bills nothing
# for these, so neither may we: charging here would pass OUR expired or over-quota platform key on to
# a team as real spend, and for a builder reselling treg it would land on their end customers' bills.
# 403 is deliberately included even though some providers use it for a genuinely caller-driven
# "resource not accessible": when it is unclear whether the provider charged us, the safe direction
# is not to charge. Absorbing a rare few micro-USD is recoverable; over-billing out of an append-only
# ledger is not.
_NOT_THE_CALLERS_FAULT = frozenset({401, 402, 403, 405, 407, 408, 429})
# A close that failed with one of these rolled back whole, so one fresh attempt is safe:
# a deadlock victim, and a statement cancelled (by the money session's statement_timeout, or by
# the lock_timeout a one-statement close sets for itself).
_RETRIED_SQLSTATES = frozenset({"40P01", "57014", "55P03"})


def _consumes_blocks(*, billable: bool, actual_micro: int | None, reserved_micro: int | None) -> bool:
    """True when this close will draw credit blocks, the existing close/deferred admission case."""
    if not billable:
        return False
    if actual_micro is not None:
        return actual_micro > 0
    return reserved_micro is None or reserved_micro > 0


def _platform_billable(status_code: int, cost_type: str) -> bool:
    """MAY a response with this status cost us money? (plan §2.2) — the status gate only.
      2xx                        → yes, the provider served it.
      4xx                        → only under `per_call`, and only when the rejection is about the
                                   CALLER'S INPUT (400/404/422 …). Even then the hold settles only
                                   when the provider REPORTS a charge for it (`_platform_settle`):
                                   no vendor has been seen billing a schema rejection. A
                                   credential/quota refusal
                                   (`_NOT_THE_CALLERS_FAULT`) is on us and is never billed — a 405
                                   rejects the method OUR catalog selected, while a 429 on a
                                   SHARED-plan key is treg's own saturation. Billing either would
                                   charge teams for our metadata or congestion. Under
                                   `per_result`/`per_success` a rejected request produced nothing.
      5xx / 3xx / network error  → no. An upstream failure is never billed to the caller.
    """
    # 204 carries no result. For success-priced tools it is the provider's standard free-miss
    # signal (including Adyntel); treating it as a paid success would settle the full estimate.
    if status_code == 204 and cost_type == "per_success":
        return False
    if 200 <= status_code < 300:
        return True
    if 400 <= status_code < 500:
        return cost_type == "per_call" and status_code not in _NOT_THE_CALLERS_FAULT
    return False


_PLATFORM_BODY_MAX = 8 * 1024 * 1024  # complete response evidence ceiling; free final downloads stream


def _observed_cost_micro(mk: MarketplaceCall, body: bytes, headers=None) -> int | None:
    """The provider's OWN reported charge for this call, in micro-USD, or None when it doesn't say."""
    return call_cost.reported(mk.cost_terms, call_cost.document(body), headers)


def rejected_submission_charge_micro(mk: MarketplaceCall, body: bytes, headers) -> int:
    """The amount a 2xx response with no accepted task settles at on the call path."""
    if (mk.settlement_basis.get("amount") or {}).get("non_deferred_charge"):
        return settlement_basis.non_deferred_charge_micro(
            mk.settlement_basis, call_cost.document(body))
    return _observed_cost_micro(mk, body, headers) or 0


def answered_submission_charge_micro(mk: MarketplaceCall, status: int, body: bytes,
                                     headers) -> int | None:
    """The amount a 2xx whose provider started no job (`answered_on_submission`) settles at: what
    the row declares for a non-deferred answer (Apollo's demographic credit when the answer carries
    an email), never the job's price. None for any other answer, which settles as usual."""
    if not (mk.async_descriptor and 200 <= status < 300):
        return None
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if answered_on_submission(mk.async_descriptor, document) is None:
        return None
    return rejected_submission_charge_micro(mk, body, headers)


def _buffer_limit(message: str) -> GatewayFailed:
    """The uncharged refusal for evidence treg will not hold: raised before any header is sent."""
    return GatewayFailed("response_buffer_limit", status_code=502, detail={
        "error": "response_buffer_limit",
        "message": f"{message}; no response was delivered and this call was not charged"})


def _with_length(raw_headers, size: int) -> tuple[tuple[bytes, bytes], ...]:
    """The upstream's headers verbatim (the relay already dropped hop-by-hop + our own), with a
    content-length that matches what we are actually about to send."""
    return tuple([(k, v) for k, v in raw_headers if k.lower() != b"content-length"]
                 + [(b"content-length", str(size).encode())])


def _as_bytes(chunk) -> bytes:
    return chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace")


def _truncated(response: UpstreamResponse, size: int) -> bool:
    return response.truncated or any(
        k.lower() == b"content-length" and (not v.isdigit() or len(v) > 20 or int(v) != size)
        for k, v in response.raw_headers)


async def _buffer_response(response: UpstreamResponse) -> tuple[UpstreamResponse, bytes]:
    """Read complete settlement evidence before sending headers; never return a prefix.

    Oversized evidence is a gateway failure, so the caller's hold and idempotency claim
    are released instead of charging from partial evidence or storing a corrupt success.
    """
    chunks, size = [], 0
    try:
        async for chunk in response.body_stream:
            raw = _as_bytes(chunk)
            size += len(raw)
            if size > _PLATFORM_BODY_MAX:
                raise _buffer_limit("upstream response exceeds treg's 8 MiB settlement buffer")
            chunks.append(raw)
        body = b"".join(chunks)
    finally:
        await response.close()

    async def buffered_body():
        yield body

    async def closed() -> None:
        return None

    out = UpstreamResponse(response.status, _with_length(response.raw_headers, len(body)),
                           buffered_body(), closed,
                           truncated=_truncated(response, len(body)))
    return out, body


_SPOOL_CHUNK = 256 * 1024
_spool_in_use = 0  # bytes held by this process's live spools, against `spool_budget_bytes`
_spool_gate: asyncio.Semaphore | None = None
_spool_gate_loop: asyncio.AbstractEventLoop | None = None


def _spool_parse_gate() -> asyncio.Semaphore:
    """`spool_parse_concurrency` parses per process, on the CURRENT loop (recreated if the loop
    changed, like `audit._get_sem`)."""
    global _spool_gate, _spool_gate_loop
    loop = asyncio.get_running_loop()
    if _spool_gate is None or _spool_gate_loop is not loop:
        _spool_gate = asyncio.Semaphore(get_settings().spool_parse_concurrency)
        _spool_gate_loop = loop
    return _spool_gate


def _release_spool(file, claimed: int) -> None:
    global _spool_in_use
    _spool_in_use -= claimed
    if file is not None:
        file.close()


class _SharedSpool:
    """One relay reference plus one per upload. Each reader has its own offset."""

    def __init__(self, file, claimed: int):
        self.file = file
        self.claimed = claimed
        self.refs = 1

    def acquire(self) -> Callable[[], None]:
        if not self.refs:
            raise ValueError("closed spool")
        self.refs += 1
        return self.release

    def release(self) -> None:
        self.refs -= 1
        if not self.refs:
            _release_spool(self.file, self.claimed)

    async def _io(self, fn, *args):
        # Cancellation cannot stop a dispatched syscall. Keep its fd live until it returns.
        work = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        self.refs += 1
        work.add_done_callback(lambda _: self.release())
        return await asyncio.shield(work)

    async def chunks(self):
        offset = 0
        while True:
            chunk = await self._io(os.pread, self.file.fileno(), _SPOOL_CHUNK, offset)
            if not chunk:
                break
            offset += len(chunk)
            yield chunk


def _copy_stream(response: UpstreamResponse, limit: int, complete: Callable[[_SharedSpool], None]) -> None:
    """Tee a free download without delaying headers. Only a clean EOF can publish it."""
    source, close = response.body_stream, response.close
    settings = get_settings()

    async def stream():
        global _spool_in_use
        try:
            spool = _SharedSpool(tempfile.TemporaryFile(dir=settings.spool_dir or None, buffering=0), 0)
        except OSError:
            spool = None
        try:
            async for chunk in source:
                if spool is not None:
                    try:
                        if (spool.claimed + len(chunk) > min(limit, settings.spool_max_bytes)
                                or _spool_in_use + len(chunk) > settings.spool_budget_bytes):
                            raise OSError("spool budget exceeded")
                        spool.claimed += len(chunk)
                        _spool_in_use += len(chunk)
                        if await spool._io(spool.file.write, chunk) != len(chunk):
                            raise OSError("short write")
                    except OSError:
                        spool.release()
                        spool = None
                yield chunk
            if spool is not None and not _truncated(response, spool.claimed):
                complete(spool)
        finally:
            if spool is not None:
                spool.release()

    wrapped = stream()

    async def finish():
        try:
            await wrapped.aclose()
        finally:
            await close()

    response.body_stream, response.close = wrapped, finish


async def _mask_spool(spool: _SharedSpool, mask, limit: int):
    """Return the spool as-is when no platform credential probe appears; else stream-mask to a fresh spool."""
    if not mask:
        return spool.claimed, spool.chunks(), None
    max_len = mask.max_needle_bytes
    overlap = max_len - 1
    hit, tail = False, b""
    async for chunk in spool.chunks():
        window = tail + chunk
        if mask.has_probe(window):
            hit = True
            break
        tail = window[-overlap:] if overlap else b""
    if not hit:
        return spool.claimed, spool.chunks(), None

    global _spool_in_use
    settings = get_settings()
    cap = min(limit, settings.spool_max_bytes)
    masked = _SharedSpool(tempfile.TemporaryFile(dir=settings.spool_dir or None, buffering=0), 0)

    async def write_part(part: bytes) -> None:
        global _spool_in_use
        if not part:
            return
        if masked.claimed + len(part) > cap or _spool_in_use + len(part) > settings.spool_budget_bytes:
            raise OSError("spool budget exceeded")
        masked.claimed += len(part)
        _spool_in_use += len(part)
        if await masked._io(masked.file.write, part) != len(part):
            raise OSError("short write")

    try:
        pending = b""
        guard = 2 * max_len - 1
        async for chunk in spool.chunks():
            pending += chunk
            if len(pending) <= guard:
                continue
            if not mask.has_probe(pending[-guard:]):
                await write_part(mask.mask(pending[:-overlap] if overlap else pending))
                pending = pending[-overlap:] if overlap else b""
            elif len(pending) >= 1024 * 1024:
                rewritten = mask.mask(pending)
                if overlap and len(rewritten) > overlap:
                    await write_part(rewritten[:-overlap])
                    pending = rewritten[-overlap:]
                else:
                    pending = rewritten
        await write_part(mask.mask(pending))
    except BaseException:
        masked.release()
        raise
    return masked.claimed, masked.chunks(), masked.release


def _project(document, paths: tuple[str, ...]) -> dict:
    """A document holding only the values at `paths`, each at its original place: `usageMetadata`
    keeps that whole object, `candidates.0.finishReason` keeps one leaf inside a one-item list.
    A path the document does not carry is simply absent, as it was in the original."""
    projection: dict = {}
    for path in paths:
        value = json_path(document, path)
        if value is None:
            continue
        parts = path.split(".")
        node: dict | list = projection
        for depth, part in enumerate(parts):
            key: int | str = int(part) if isinstance(node, list) else part
            if isinstance(node, list):
                node.extend({} for _ in range(key + 1 - len(node)))
            if depth == len(parts) - 1:
                node[key] = value
                break
            want = list if parts[depth + 1].isdigit() else dict
            current = node[key] if isinstance(node, list) else node.get(key)
            if not isinstance(current, want):
                node[key] = want()
            node = node[key]
    return projection


def _spool_evidence(file, paths: tuple[str, ...]) -> bytes:
    """The values at `paths` in a spooled JSON object, re-serialized in place; b"" when the body
    is not a JSON object. Parsing the whole document is deliberate: a correct parser must scan every
    byte anyway, and the stdlib one does it at C speed (a 23 MB answer in ~30 ms). Peak memory is
    about three times the body (bytes, decoded text, parsed strings), bounded by `spool_max_bytes`
    and `spool_parse_concurrency`."""
    file.seek(0)
    try:
        document = json.load(file)
    except (ValueError, RecursionError):
        return b""
    if not isinstance(document, dict):
        return b""
    return json.dumps(_project(document, paths)).encode()


async def _spool_response(
    response: UpstreamResponse, keys: tuple[str, ...],
) -> tuple[UpstreamResponse, bytes, int]:
    """Read a large metered 2xx to disk, settle from its evidence keys, relay it verbatim.

    The `_buffer_response` contract - complete evidence before headers, never a prefix, an
    oversized body fails uncharged - with the body in an anonymous temp file instead of RAM, so a
    provider that inlines media in its JSON (Gemini's base64 images) can be metered. Returns the
    replay response, the evidence (a small JSON object of `keys`, b"" when the body is not a JSON
    object) and the body's size. The file is unlinked from creation, so a crash leaks nothing on
    disk; the last reader to close returns its budget."""
    global _spool_in_use
    settings = get_settings()
    file = None
    size = claimed = 0

    def claim(total: int) -> None:
        """Hold budget for `total` bytes of this body; refuse (uncharged) when the process has no
        room. Admission is all at once when the provider declares a length, so concurrent large
        answers are admitted or refused whole instead of all stalling half-read."""
        nonlocal claimed
        global _spool_in_use
        if total > settings.spool_max_bytes:
            raise _buffer_limit(
                f"upstream response exceeds treg's {settings.spool_max_bytes // (1024 * 1024)} "
                "MiB settlement limit")
        if total > claimed:
            if _spool_in_use + total - claimed > settings.spool_budget_bytes:
                raise _buffer_limit("treg is settling too many large responses right now; this "
                                    "is temporary, retry shortly")
            _spool_in_use += total - claimed
            claimed = total

    try:
        try:
            declared = next((v for k, v in response.raw_headers
                             if k.lower() == b"content-length"), b"")
            if declared.isdigit():
                claim(int(declared))
            file = tempfile.TemporaryFile(dir=settings.spool_dir or None)
            pending = bytearray()
            async for chunk in response.body_stream:
                raw = _as_bytes(chunk)
                claim(size + len(raw))
                size += len(raw)
                pending += raw
                if len(pending) >= _SPOOL_CHUNK:
                    await asyncio.to_thread(file.write, pending)
                    pending.clear()
            if pending:
                await asyncio.to_thread(file.write, pending)
        finally:
            await response.close()
        async with _spool_parse_gate():
            evidence = await asyncio.to_thread(_spool_evidence, file, keys)
    except BaseException:
        _release_spool(file, claimed)
        raise

    spool = _SharedSpool(file, claimed)

    async def close() -> None:
        release()

    out = UpstreamResponse(response.status, _with_length(response.raw_headers, size), spool.chunks(), close,
                           spool=spool, truncated=_truncated(response, size))
    release = weakref.finalize(out, spool.release)
    return out, evidence, size


async def _read_evidence(
    mk: MarketplaceCall, response: UpstreamResponse,
) -> tuple[UpstreamResponse, bytes, int | None]:
    """Complete settlement evidence for a metered or owned-poll answer: the whole body in memory,
    or, for a metered 2xx on an endpoint declaring `spooled_response`, the body on disk and the
    keys its usage settlement reads. The third value is the spooled size, None when the body is in memory.
    A routed child always reads into memory: its parent builds the answer from the child's body."""
    if (mk.spooled_evidence and mk.metered and mk.deferred is None
            and 200 <= response.status < 300):
        return await _spool_response(response, mk.spooled_evidence)
    response, body = await _buffer_response(response)
    return response, body, None


async def _peek_stream_head(response: UpstreamResponse, limit: int) -> tuple[UpstreamResponse, bytes]:
    """Read at most ``limit`` response bytes for evidence, then replay every byte to the caller.

    Unmetered calls retain their streaming contract. The consumed chunks are yielded first by the
    replacement response, followed by the untouched iterator; the relay's upstream-close background
    task moves with it and therefore still runs after the caller finishes reading.
    """
    iterator = response.body_stream.__aiter__()
    consumed: list[bytes] = []
    head = bytearray()
    while len(head) < limit:
        try:
            chunk = await iterator.__anext__()
        except StopAsyncIteration:
            break
        raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace")
        consumed.append(raw)
        head.extend(raw[:limit - len(head)])

    async def replay():
        for chunk in consumed:
            yield chunk
        async for chunk in iterator:
            yield chunk

    out = UpstreamResponse(response.status, response.raw_headers, replay(), response.close)
    return out, bytes(head)
async def _read_whole_if_small(
    response: UpstreamResponse, limit: int,
) -> tuple[UpstreamResponse, bytes | None]:
    """Read an own-key answer whole when it fits `limit` bytes, else replay it untouched.

    The archive records own-key answers too, and a recording needs the complete body. Reading up
    to `limit` (the archive's own body cap, 2 MB by default) before sending headers costs an
    own-key call the same bounded buffering a metered call already pays; an answer that does not
    fit streams on from the first byte past the limit and is NOT recorded — never a prefix. A
    declared Content-Length above the limit skips the read entirely. An upstream that fails during
    the read is closed here, since no response carries it on; a cancelled read is left to the
    caller's cancellation cleanup, which closes it."""
    declared = next((v for k, v in response.raw_headers if k.lower() == b"content-length"), None)
    if declared is not None:
        try:
            if int(declared) > limit:
                return response, None
        except ValueError:
            pass
    iterator = response.body_stream.__aiter__()
    consumed: list[bytes] = []
    size = 0
    complete = False
    try:
        while size <= limit:
            try:
                chunk = await iterator.__anext__()
            except StopAsyncIteration:
                complete = True
                break
            raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace")
            consumed.append(raw)
            size += len(raw)
    except Exception:
        await response.close()
        raise
    if complete:
        body = b"".join(consumed)

        async def whole():
            yield body

        return UpstreamResponse(response.status, response.raw_headers, whole(), response.close), body

    async def replay():
        for chunk in consumed:
            yield chunk
        async for chunk in iterator:
            yield chunk

    return UpstreamResponse(response.status, response.raw_headers, replay(), response.close), None


@dataclass(frozen=True)
class SettleDecision:
    """What closing one metered hold decides, before any ledger write. Amounts are RAW micro-USD
    except `charged_micro`, the margined amount the ledger takes from the balance."""

    billable: bool
    reason: str
    observed_micro: int | None
    actual_micro: int | None
    charged_micro: int
    repeat_percent: int


def decide_settle(
    mk: MarketplaceCall, status_code: int | None, body: bytes = b"", *, headers=None,
    reason: str = "", observed_override: int | None = None, cached_hit: bool = False,
    cached_repeat: bool = False, cached_headers: dict | None = None,
) -> SettleDecision:
    """The decision half of `_platform_settle`: charge or release, and how much. Pure: no session,
    no network; reads the catalog and settings of this checkout. `cached_headers` are the
    reported-charge headers the archive stored with a hit's answer ({name: value or None}); a hit
    whose snapshot stored none for the row's header settles with that figure unknown."""
    header = ((mk.cost_terms.get("settle") or {}).get("reported") or {}).get("header")
    if cached_hit and header and header.lower() in (cached_headers or {}):
        # The figure the archive stored with this answer, read as the live answer read it.
        stored = cached_headers[header.lower()]
        headers, cached_hit = ({header: stored} if stored is not None else {}), False
    billable, reason, observed, actual = _decide(mk, status_code, body, headers, reason,
                                                 observed_override, cached_hit)
    repeat_percent = get_settings().archive_hit_repeat_price_percent
    if billable and cached_repeat and actual is not None:
        # The repeat price: the team already paid full price for this question once (live or
        # hit); this stored answer costs the configured share. Applied to the RAW amount so the
        # margin rule stays the ledger's alone. Floor division, never rounding up a discount.
        actual = actual * repeat_percent // 100
    if mk.deferred is not None and billable and actual == 0:
        # A routed child the provider reported free (a miss on a per-success rate card): there is
        # nothing for the parent to decide, so it is released below like any unbilled child.
        billable, reason = False, reason or "free_answer"
    charged = (ledger.with_margin(actual) if actual is not None
               else ledger.with_margin(mk.estimate_micro)) if billable else 0
    return SettleDecision(billable=billable, reason=reason, observed_micro=observed,
                          actual_micro=actual, charged_micro=charged, repeat_percent=repeat_percent)


def _capacity_release(mk: MarketplaceCall, status_code: int, headers, body: bytes) -> str:
    """`capacity_<kind>` when a platform answer is OUR account running dry, else ""."""
    if mk.tier != "platform":
        return ""
    signal = capacity_signatures.classify(mk.provider, status_code, headers, body[:4096])
    return f"capacity_{signal.kind}" if capacity_signatures.is_exhausting(signal) else ""


def _decide(mk: MarketplaceCall, status_code: int | None, body: bytes, headers, reason: str,
            observed_override: int | None,
            cached_hit: bool = False) -> tuple[bool, str, int | None, int | None]:
    """The settlement order (`call.cost`): no answer and a 3xx or 5xx release; a 4xx releases
    unless it reports a charge the row reads (`settle.reported.ok_only`) and is the caller's fault;
    a 2xx is billed by `free_when`, the reported charge, the outcome and `bill`, then the `settle`
    form; and an answer that would be billed is released when it carries a capacity signature. A
    `cached_hit` has no provider headers, so a header-reported charge is unknown on it."""
    if status_code is None or not (200 <= status_code < 300 or 400 <= status_code < 500):
        return False, reason, None, None
    doc = call_cost.document(body)
    if 400 <= status_code < 500:
        rule = (mk.cost_terms.get("settle") or {}).get("reported") or {}
        figure = (observed_override if observed_override is not None
                  else None if rule.get("ok_only")
                  else call_cost.reported(mk.cost_terms, doc, headers, archived=cached_hit))
        billable = bool(figure) and status_code not in _NOT_THE_CALLERS_FAULT
        observed = actual = figure if billable else None
        if not billable and _platform_billable(status_code, mk.cost_type):
            return False, (_capacity_release(mk, status_code, headers, body)
                           or f"rejected_unbilled_{status_code}"), None, None
    elif observed_override is not None:
        billable, observed, actual = True, observed_override, observed_override
    else:
        billable = True
        observed, actual = call_cost.charge(
            mk.cost_terms, mk.settlement_basis, mk.estimate_micro, status_code, doc, raw=body,
            headers=headers, request_data=mk.request_data, archived=cached_hit)
    if billable and (capacity := _capacity_release(mk, status_code, headers, body)):
        return False, capacity, None, None
    return billable, reason, observed, actual


async def _record_free_tag_calls(org_id: int, call_ref: str, tags: dict[str, str]) -> None:
    """A tagged holdless call's $0 tag rows, on their own short session outside money admission.
    Never raises: a lost row costs one call in a per-tag count, not money."""
    try:
        async with session_maker() as db:
            ledger.record_free_tag_calls_in_transaction(db, org_id, call_ref, tags)
            await db.commit()
    except Exception:
        logging.getLogger("treg.ledger").exception(
            "holdless_tag_rows_lost org_id=%s call_ref=%s", org_id, call_ref)


def _paid_nothing(decision: SettleDecision) -> bool:
    """No provider-reported cost and nothing billable: the call cost the provider account nothing,
    whatever share of a charge the team's balance could then cover."""
    return not decision.observed_micro and not (
        decision.billable and (decision.actual_micro or decision.charged_micro))


async def _platform_settle(
    mk: MarketplaceCall, status_code: int | None, body: bytes = b"", *, headers=None,
    reason: str = "", finalized: Callable[[], None] | None = None,
    observed_override: int | None = None, overflow_via: str | None = None,
    archive_use: tuple[int, str] | None = None, cached_hit: bool = False,
    cached_repeat: bool = False, cached_headers: dict | None = None,
) -> tuple[int, int | None]:
    """Close the hold for a metered call → (charged_micro, observed_micro). `charged_micro` is what
    actually hit the org's balance (0 on a release) — the number the Activity feed must show, because
    the estimate alone over-reports a released call as spend.

    `archive_use` = (org_id, key_hash) of the archived question this call was billed for, live or
    hit: the settle transaction also marks the team as having paid for it. `cached_hit` says the
    archive answered instead of the vendor; `cached_repeat` adds that the team had already paid
    for this question - the one pricing difference a hit has: it settles at
    `archive_hit_repeat_price_percent` of what the live call would cost.

    `status_code=None` means the provider never answered us (our own 4xx, an injection error, a network
    failure) — always a release, never a charge, whatever the endpoint's billing type says.

    Never raises: the caller already has their answer (or their error), and a ledger hiccup must not
    turn a served call into a 500. A hold that fails to close is not lost money either — the reaper
    releases it, which errs in the org's favour. Runs on its OWN session because the request's session
    may be mid-rollback from the very error we are releasing for."""
    await trial.finish_place(mk, keep=trial.keeps_place(status_code, cached_hit=cached_hit))
    if mk.metered and mk.holdless:
        decision = decide_settle(mk, status_code, body, headers=headers, reason=reason,
                                 observed_override=observed_override, cached_hit=cached_hit,
                                 cached_headers=cached_headers, cached_repeat=cached_repeat)
        mk.settled_free = _paid_nothing(decision)
        if mk.sponsored:
            mk.sponsored_charge_micro = decision.charged_micro
            raw_cost = (max(0, int(mk.estimate_micro if decision.actual_micro is None
                                   else decision.actual_micro))
                        if decision.billable else 0)
            mk.sponsored_cost_micro = raw_cost
            if decision.billable and raw_cost > mk.held_micro:
                logging.getLogger("treg").error(
                    "event=sponsored_charged_above_price endpoint=%s provider=%s actual_micro=%s "
                    "price_micro=%s", mk.endpoint_id, mk.provider, raw_cost, mk.held_micro)
        elif decision.charged_micro:
            logging.getLogger("treg.ledger").error(
                "holdless call on %s computed a charge of %s micro; nothing was held, treg absorbs it",
                mk.endpoint_id, decision.charged_micro)
        tagged, mk.holdless_tags = mk.holdless_tags, None
        if tagged is not None and decision.billable:
            await _record_free_tag_calls(mk.payer_org_id, *tagged)
        if finalized is not None:
            finalized()
        return 0, decision.observed_micro
    if not mk.metered or not mk.call_id:
        return 0, None
    decision = decide_settle(mk, status_code, body, headers=headers, reason=reason,
                             observed_override=observed_override, cached_hit=cached_hit,
                             cached_headers=cached_headers, cached_repeat=cached_repeat)
    mk.settled_free = _paid_nothing(decision)
    billable, reason, observed, actual = (
        decision.billable, decision.reason, decision.observed_micro, decision.actual_micro)
    repeat_percent = decision.repeat_percent
    # `overflow_via`: the aggregator that served this overflow child and reported its price.
    call_id, mk.call_id = mk.call_id, None  # closing is once-only, even if two paths try
    charged = 0
    deferrable = mk.deferred is not None and billable and status_code is not None
    meta = {"provider": mk.provider, "status_code": status_code, "cost_type": mk.cost_type,
            "cost_source": ("aggregator" if overflow_via is not None else
                            "provider" if observed is not None else
                            mk.settlement_basis.get("amount", {}).get("kind", "estimate")),
            **({"served_via": f"overflow:{overflow_via}"} if overflow_via else {}),
            **({"cached": True, "cache_price_percent": repeat_percent if cached_repeat else 100}
               if cached_hit else {})}
    if mk.allowance_epoch is not None and mk.allowance_tags:
        meta["tags"] = dict(mk.allowance_tags)
    if mk.allowance_epoch is not None and deferrable:
        # A routed child that took from the allowance: its parent charges or gives back the take
        # (`close_deferred`), as it settles or releases a deferred hold.
        epoch, mk.allowance_epoch = mk.allowance_epoch, None
        mk.allowance_marked = False
        mk.deferred.append(DeferredSettle(
            call_id=call_id, billable=billable, actual_micro=actual, archive_use=archive_use,
            payer_org_id=mk.payer_org_id, reserved_micro=mk.reserved_micro,
            reserved_at=mk.reserved_at, reason=reason or f"not_billable_{status_code}",
            meta=meta, epoch=epoch, endpoint_id=mk.endpoint_id))
        if finalized is not None:
            finalized()
        return decision.charged_micro, observed
    if mk.allowance_epoch is not None:
        # Reserved from the team's allowance: there is no hold to close. The charge is queued
        # and the unused part goes back to the counter; a release writes nothing at all.
        epoch, mk.allowance_epoch = mk.allowance_epoch, None
        marked, mk.allowance_marked = mk.allowance_marked, False
        mk.allowance_charged = billable
        charged = await allowance_runtime.finish(
            mk.payer_org_id, call_id, epoch, mk.reserved_micro or 0, endpoint_id=mk.endpoint_id,
            billable=billable, actual_micro=actual, archive_use=archive_use if billable else None,
            marked=marked, meta=meta)
        if finalized is not None:
            finalized()
        return charged, observed
    if deferrable:
        # A routed child: the parent decides whether the caller pays (a routed call that fails
        # charges nothing). Leave the hold open, hand the parent what this settle WOULD do, and
        # tell the child it is finished. The parent closes it exactly once (`close_deferred`);
        # a crash in between leaves the hold to the reaper, which releases in the caller's favour.
        # A child that charges nothing (a free miss, an error) is released below, NOW: the parent
        # would close it at zero anyway, and an open hold made the next child's reserve answer a
        # false 402 on a balance that covers each child in turn.
        mk.deferred.append(DeferredSettle(
            call_id=call_id, billable=billable, actual_micro=actual, archive_use=archive_use,
            payer_org_id=mk.payer_org_id, reserved_micro=mk.reserved_micro,
            reserved_at=mk.reserved_at, reason=reason or f"not_billable_{status_code}",
            meta=meta))
        if finalized is not None:
            finalized()
        return decision.charged_micro, observed

    # A block draw keeps the close lease. A release or a full refund still updates the balance
    # row, so it takes the release lease instead of an empty admit. One admit, around this session.
    consumes_blocks = _consumes_blocks(
        billable=billable, actual_micro=actual, reserved_micro=mk.reserved_micro)
    admission_operation = "close" if consumes_blocks else "release"
    try:
        admission_orgs = money_admission.require_balance_orgs([mk.payer_org_id])
    except money_admission.AdmissionRefused:
        logging.getLogger("treg.ledger").error(
            "settle/release refused before checkout for call %s: missing org identity", call_id)
        return charged, observed

    async def _close() -> int:
        with observe_money("close", call_id=call_id) as timing:
            if _closes_alone():
                alone = await _close_alone(
                    ledger.HoldClose(call_id, billable, actual,
                                     reason or f"not_billable_{status_code}",
                                     meta if billable else {
                                         "provider": mk.provider, "cost_type": mk.cost_type,
                                         "status_code": status_code}),
                    operation="close", org_id=mk.payer_org_id, reserved_micro=mk.reserved_micro,
                    reserved_at=mk.reserved_at, admission_operation=admission_operation,
                    archive_use=archive_use, timing=timing, finalized=finalized)
                if alone is not None:
                    charged, frozen = alone
                    if frozen is not None:
                        await asyncio.shield(frozen)
                    return charged
            async with (
                money_admission.admit(admission_orgs, operation=admission_operation,
                                      max_wait_s=hold_admission_wait_s([mk.reserved_at])),
                money_session(session_maker()) as db,
            ):
                mark_money(db, "close", call_id=call_id)
                with timing.phase("ledger"):
                    if billable:
                        charged = await ledger.settle_in_transaction(db, call_id, actual, meta={
                            "provider": mk.provider, "status_code": status_code, "cost_type": mk.cost_type,
                            "cost_source": ("aggregator" if overflow_via is not None else
                                            "provider" if observed is not None else
                                            mk.settlement_basis.get("amount", {}).get("kind", "estimate")),
                            **({"served_via": f"overflow:{overflow_via}"} if overflow_via else {}),
                            **({"cached": True,
                                "cache_price_percent": repeat_percent if cached_repeat else 100}
                               if cached_hit else {})})
                        if archive_use is not None:
                            with money_stage(db, "archive_use"):
                                await archive.note_org_use_in_transaction(db, archive_use[0], archive_use[1])
                    else:
                        await ledger.release_in_transaction(
                            db, call_id, reason=reason or f"not_billable_{status_code}",
                            meta={"provider": mk.provider, "cost_type": mk.cost_type,
                                  "status_code": status_code})
                        charged = 0
                    overran = await allowance_runtime.overran(
                        db, mk.payer_org_id, charged, mk.reserved_micro)
                with timing.phase("commit"):
                    await db.commit()
                frozen = allowance_runtime.freeze(mk.payer_org_id) if overran else None
                if finalized is not None:
                    finalized()
            if frozen is not None:
                await asyncio.shield(frozen)
            return charged

    try:
        # _close exits its session on failure, rolling back all staged money writes.
        # Another failure goes to the log and leaves the hold for the reaper. No upstream call is
        # repeated.
        charged = await _once_more_if_busy(_close)
    except Exception as exc:
        logging.getLogger("treg.ledger").error(
            "settle/release failed for call %s (%s, status %s): %s",
            call_id, mk.endpoint_id, status_code, exc, exc_info=True)
    return charged, observed


def _closes_alone() -> bool:
    """Whether a close that is a transaction of its own goes as one statement. SQLite has neither
    the statement nor a round trip to save."""
    return (get_settings().money_one_statement
            and session_maker.kw["bind"].dialect.name == "postgresql")


async def _close_alone(
    closing: ledger.HoldClose, *, operation: str, org_id: int | None, reserved_micro: int | None,
    reserved_at: float | None, admission_operation: str, archive_use: tuple[int, str] | None,
    timing, finalized: Callable[[], None] | None = None,
) -> tuple[int, asyncio.Future | None] | None:
    """Close one hold in one statement, committed when it answers -> (charged_micro, the freeze
    it owed, if any). None when the statement claimed nothing: the ordinary close decides.

    A failure the server reports rolled the whole statement back. A statement this process had to
    cancel (`ONE_STATEMENT_LIMIT_S`) is None too: whether it committed first shows in the hold,
    which the ordinary close finds open or gone. A lost connection leaves the outcome unknown,
    like a COMMIT whose answer is lost: it is not tried again, and a hold left open is the
    reaper's."""
    also = (archive.org_use_with_settlement(*archive_use)
            if closing.settle and archive_use is not None else None)
    async with (
        money_admission.admit(money_admission.require_balance_orgs([org_id]),
                              operation=admission_operation,
                              max_wait_s=hold_admission_wait_s([reserved_at])),
        money_session(session_maker(), autocommit=True) as db,
    ):
        mark_money(db, operation, call_id=closing.call_id)
        with timing.phase("ledger"):
            try:
                async with asyncio.timeout(ONE_STATEMENT_LIMIT_S):
                    closed = await ledger.close_hold_alone(db, closing, also=also)
            except TimeoutError:
                closed = None
        if closed is None:
            return None
        with timing.phase("commit"):
            await db.commit()
        charged = closed.amount_micro if closing.settle else 0
        try:
            # Read after the charge is committed: an allowance opened since is seen, and one
            # whose refill has not committed yet reads the balance after the charge.
            overran = await allowance_runtime.overran(db, org_id, charged, reserved_micro)
        except asyncio.CancelledError:
            allowance_runtime.freeze(org_id)   # the charge stands, and nobody asks again
            raise
        except Exception:  # noqa: BLE001 - unread is owed: a freeze too many costs one refill
            overran = True
        frozen = allowance_runtime.freeze(org_id) if overran else None
        if finalized is not None:
            finalized()
        return charged, frozen


async def _once_more_if_busy(close):
    """Run a money close; after a failure that left nothing behind, run it once more in a fresh
    transaction after a short pause.

    asyncpg deadlocks arrive as SQLAlchemy DBAPIError with SQLSTATE on its orig wrapper. Retry
    only 40P01, 57014 (a statement the money session's statement_timeout cancelled, which aborts
    the transaction) and a refused connection (raised before any statement ran), never an
    error-message match or an arbitrary database failure."""
    try:
        return await close()
    except (*DB_BUSY_ERRORS, DBAPIError) as exc:
        if (isinstance(exc, DBAPIError)
                and getattr(exc.orig, "sqlstate", None) not in _RETRIED_SQLSTATES
                and not is_db_busy(exc)):
            raise
    await asyncio.sleep(0.5)
    return await close()


@dataclass
class DeferredSettle:
    """One routed child's hold, or its allowance take (`epoch`), left open for its parent to
    close (`close_deferred`)."""

    call_id: str
    billable: bool
    actual_micro: int | None
    archive_use: tuple[int, str] | None
    reason: str
    meta: dict
    payer_org_id: int | None = None
    reserved_micro: int | None = None
    reserved_at: float | None = None
    epoch: int | None = None
    endpoint_id: str = ""


def hold_admission_wait_s(reserved_at: list[float | None]) -> float | None:
    """What the oldest of these holds can still spend waiting for admission and leave half the
    reaper's grace for the settlement session: past `hold_ttl_s()` another reserve may reap it."""
    known = [at for at in reserved_at if at is not None]
    if not known:
        return None
    age = time.monotonic() - min(known)
    return ledger.hold_ttl_s() - age - get_settings().hold_grace_s / 2


async def close_deferred(items: list[DeferredSettle], *, charge: bool, why: str = "",
                         mark: str | None = None) -> int:
    """Close every hold a routed call's children left open, exactly once each, in one transaction.
    `charge=True` settles each billable one as its own settle would have; `charge=False` releases all
    of them, because a routed call that fails charges the caller nothing. Returns what was charged.
    Never raises: a hold that fails to close is released later by the reaper, in the caller's favour.

    A child's allowance take is finished the same way, before the holds: its charge queued or the
    take given back (`_finish_takes`). `mark` is the routed root's in-flight mark, which every
    queued charge keeps until it is written."""
    if not items:
        return 0
    pending, items[:] = list(items), []
    takes = [d for d in pending if d.epoch is not None]
    pending = [d for d in pending if d.epoch is None]
    taken = await _finish_takes(takes, charge=charge, why=why, mark=mark) if takes else 0
    if not pending:
        return taken
    # One session closes every hold. A batch that draws blocks stays `deferred` and also leases
    # orgs that this same session only refunds. A batch that only releases or refunds is `release`.
    consumes = any(_consumes_blocks(
        billable=charge and d.billable, actual_micro=d.actual_micro, reserved_micro=d.reserved_micro)
        for d in pending)
    admission_operation = "deferred" if consumes else "release"

    async def _close_all() -> tuple[int, list]:
        with observe_money("deferred", batch_size=len(pending)) as timing:
            if len(pending) == 1 and _closes_alone():
                d, settles = pending[0], charge and pending[0].billable
                alone = await _close_alone(
                    ledger.HoldClose(d.call_id, settles, d.actual_micro,
                                     d.reason if charge else (why or "routed_call_failed"), d.meta),
                    operation="deferred", org_id=d.payer_org_id, reserved_micro=d.reserved_micro,
                    reserved_at=d.reserved_at, admission_operation=admission_operation,
                    archive_use=d.archive_use, timing=timing)
                if alone is not None:
                    return (alone[0] if settles else 0), [alone[1]]
            async with (
                money_admission.admit(
                    admission_orgs, operation=admission_operation,
                    max_wait_s=hold_admission_wait_s([d.reserved_at for d in pending])),
                money_session(session_maker()) as db,
            ):
                mark_money(db, "deferred", batch_size=len(pending))
                with timing.phase("ledger"):
                    amounts = await ledger.close_holds_in_transaction(db, [
                        ledger.HoldClose(
                            d.call_id, charge and d.billable, d.actual_micro,
                            d.reason if charge else (why or "routed_call_failed"), d.meta)
                        for d in pending
                    ])
                    total = sum(amount for d, amount in zip(pending, amounts) if charge and d.billable)
                    # Archive marks take row/unique-key locks after ALL money writes, including
                    # zero-cost batches. The batch writer keeps a stable order and counts repeats
                    # without one database round trip per child while money locks remain held.
                    uses = [d.archive_use for d in pending
                            if charge and d.billable and d.archive_use is not None]
                    if uses:
                        with money_stage(db, "archive_use"):
                            await archive.note_org_uses_in_transaction(db, uses)
                    overran = sorted({
                        d.payer_org_id for d, amount in zip(pending, amounts)
                        if await allowance_runtime.overran(
                            db, d.payer_org_id, amount, d.reserved_micro)})
                with timing.phase("commit"):
                    await db.commit()
                return total, [allowance_runtime.freeze(org_id) for org_id in overran]

    try:
        admission_orgs = money_admission.require_balance_orgs([d.payer_org_id for d in pending])
        # A failed attempt has rolled back: every hold is still open for the next one.
        total, frozen = await _once_more_if_busy(_close_all)
        for tried in frozen:
            if tried is not None:
                await asyncio.shield(tried)
    except Exception as exc:
        logging.getLogger("treg.ledger").error(
            "closing %d deferred routed holds (charge=%s) failed: %s", len(pending), charge, exc,
            exc_info=True)
        return taken
    return taken + total


async def _finish_takes(takes: list[DeferredSettle], *, charge: bool, why: str,
                        mark: str | None) -> int:
    """Finish each child's take once: charge a billable one when the routed call answers, give
    back every other. A take older than `hold_ttl_s()` is given back as the reaper releases a
    hold that old, in the caller's favour: the allowance hold it came from may be closed by now."""
    oldest = time.monotonic() - ledger.hold_ttl_s()
    calls = []
    for d in takes:
        billable = charge and d.billable and (d.reserved_at is None or d.reserved_at > oldest)
        calls.append(allowance_runtime.finish(
            d.payer_org_id, d.call_id, d.epoch, d.reserved_micro or 0, endpoint_id=d.endpoint_id,
            billable=billable, actual_micro=d.actual_micro,
            archive_use=d.archive_use if billable else None,
            marked=billable and mark is not None, mark_id=mark if billable else None,
            meta=d.meta if billable else {**d.meta, "reason": why or d.reason}))
    return sum(await asyncio.gather(*calls))


async def _finish_cancelled_call(
    claim: tuple[int, str, str] | None,
    mk: MarketplaceCall | None,
    call_ref: str,
    response: UpstreamResponse | None = None,
    *,
    trusted_org_id: int | None = None,
    sent: bool = False,
    dispatched: bool = False,
) -> None:
    """Finish compensation before propagating cancellation from a call that may have reserved.

    A cancel normally returns the hold. A `bill.cancelled: charged` row (a budget bought from the provider)
    is the exception once the request has `sent`: the provider may already have added the units,
    and a retry with the same purchase id would then settle at 0, so the hold is charged instead."""
    charge_hold = False
    if sent and mk is not None and mk.metered:
        ep = catalog_store.load().by_id.get(mk.endpoint_id) or {}
        charge_hold = (ep.get("bill") or {}).get("cancelled") == "charged"
    # A cancelled request cannot own this cleanup: another cancellation while it is returning the
    # first one would strand the upstream response, hold, or idempotency label halfway through.
    async def _cleanup() -> None:
        # Every branch contains its own failure: raising here would replace the original cancellation
        # when shield joins this task, instead of letting the remaining compensation finish.
        # Only a request the transport started writing to the provider may have spent its credit:
        # the trial place stays. One still waiting for a connection, or an archive answer, gives
        # it back.
        await trial.finish_place(mk, keep=dispatched)
        if response is not None:
            try:
                await response.close()
            except (Exception, asyncio.CancelledError):
                logging.getLogger("treg.proxy").error(
                    "upstream close failed for cancelled call %s", call_ref, exc_info=True)
        # A holdless parent never had a hold; only a started overflow child may have one.
        hold_ids = ([] if mk is None or not mk.metered else
                    [hold_id for hold_id, possible in (
                        (call_ref, not mk.holdless),
                        (f"{call_ref}:overflow", not mk.holdless or mk.overflow_hold_possible),
                    ) if possible])
        if mk is not None and mk.metered:
            mk.call_id = None
        if mk is not None and mk.allowance_epoch is not None:
            # The parent reserved from the allowance, so it has no hold: return the take (or
            # charge it, when the purchase was already sent). An overflow child keeps its hold.
            epoch, mk.allowance_epoch = mk.allowance_epoch, None
            marked, mk.allowance_marked = mk.allowance_marked, False
            mk.allowance_charged = charge_hold
            hold_ids = [hold_id for hold_id in hold_ids if hold_id != call_ref]
            await allowance_runtime.finish(
                mk.payer_org_id, call_ref, epoch, mk.reserved_micro or 0,
                endpoint_id=mk.endpoint_id, billable=charge_hold, marked=marked,
                meta={"provider": mk.provider, "cost_type": mk.cost_type, "status_code": None,
                      "reason": "call_cancelled_after_purchase_sent",
                      **({"tags": dict(mk.allowance_tags)} if mk.allowance_tags else {})})
        if hold_ids:
            # `ledger.reserve` may have committed without returning, so `mk.call_id` is not an
            # authority here. The pre-reserve call_ref is the hold id in either outcome, and release
            # conditionally claims it: committed means refund, rolled back means a safe no-op.
            try:
                # A parent reserve already stored mk.payer_org_id. Overflow cancel passes
                # the authenticated caller instead, including skip-direct, where the parent
                # field stays empty. Do not copy that caller onto the parent.
                release_org = trusted_org_id if trusted_org_id is not None else mk.payer_org_id
                # Upstream close already finished above. The lease covers only this balance session.
                async with (
                    money_admission.admit(
                        money_admission.require_balance_orgs([release_org]), operation="release",
                        max_wait_s=hold_admission_wait_s([mk.reserved_at])),
                    money_session(session_maker()) as cleanup_db,
                ):
                    # The parent hold AND the overflow child's (`{call_ref}:overflow`): each release is a
                    # conditional claim, so a hold that never existed or was already closed is a safe no-op, and
                    # both are released exactly once.
                    await ledger.close_holds_in_transaction(cleanup_db, [
                        ledger.HoldClose(
                            hold_id, charge_hold and hold_id == call_ref,
                            reason=("call_cancelled_after_purchase_sent"
                                    if charge_hold and hold_id == call_ref else "call_cancelled"),
                            meta={"provider": mk.provider, "cost_type": mk.cost_type,
                                  "status_code": None})
                        for hold_id in hold_ids
                    ])
                    await cleanup_db.commit()
            except (Exception, asyncio.CancelledError):
                logging.getLogger("treg.ledger").error(
                    "cancellation release failed for call %s", call_ref, exc_info=True)
        if mk is not None and mk.allowance_charged:
            # The charge stands, so the key must not run again: the claim stays pending for a
            # retry to resolve from the charge once it is written (`_resolve_stale_claim`).
            return
        try:
            await _release_idempotent_claim(claim)
        except (Exception, asyncio.CancelledError):
            logging.getLogger("treg.idempotency").error(
                "cancellation claim release failed for call %s", call_ref, exc_info=True)

    cleanup = asyncio.create_task(_cleanup())
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # A repeated cancel may interrupt the shield await, but not its child. Keep joining the
            # same cleanup task so compensation completes before the original cancellation escapes.
            continue
    await cleanup
async def _note_capacity_signal(mk: MarketplaceCall, status_code: int, headers, body: bytes) -> str | None:
    """After a tier-4 answer: did the provider just tell us OUR account is out? A confirmed balance/
    quota signature (domain.capacity.signatures) is a strike on the breaker (domain.capacity.marks);
    the second strike locks the provider so the next call is refused before a hold exists.
    Burst/unknown 429s only log (D′ smooths them). Runs after the settle, on its own short session,
    and never raises. Platform tier only: an org's own key running dry is the org's business, and an
    oauth-billed connect has no shared account to mark. Returns the signal kind for the audit funnel."""
    if mk.tier != "platform":
        return None
    signal = None
    try:
        signal = capacity_signatures.classify(mk.provider, status_code, headers, body[:4096])
        if signal is None:
            return None
        where = {"provider": mk.provider, "slot": keyslots.capacity_slot(mk.key_slot),
                 "endpoint_id": mk.endpoint_id, "kind": signal.kind, "status": status_code}
        if capacity_signatures.is_exhausting(signal):
            lock = await capacity_marks.strike(
                mk.provider, endpoint_id=mk.endpoint_id, kind=signal.kind,
                resets_at=signal.resets_at, slot=keyslots.capacity_slot(mk.key_slot),
                note=f"{signal.kind} signature on {mk.endpoint_id}: {signal.detail[:80]}")
            capacity_view.invalidate()
            # A signature meeting a lock already in place says nothing new: the request log
            # carries each refused or relayed call, so only the transitions are events.
            if lock is not None and lock.opened:
                capacity_events.emit("lock_opened", **where, key=lock.key, lock_id=lock.lock_id,
                                     strikes=lock.strikes, first_signal_at=lock.first_signal_at,
                                     opened_at=lock.opened_at, until=lock.until)
            elif lock is not None and not lock.is_active():
                capacity_events.emit("strike", **where, key=lock.key, strikes=lock.strikes)
        elif signal.kind == "edge_block":  # not our account: no mark, but worth a look
            capacity_events.emit("edge_block", **where)
        elif signal.kind == "unrecorded":  # a vendor phrase the table lacks: for a person to record
            capacity_events.emit("unrecorded", **where, phrase=signal.detail)
        else:
            capacity_events.emit("rate", **where, retry_after_s=signal.retry_after_s)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.getLogger("treg.capacity").warning("capacity signal handling failed", exc_info=True)
    return signal.kind if signal is not None else None


async def _note_capacity_recovery(mk: MarketplaceCall) -> None:
    """After a tier-4 2xx: clear pending strikes on the endpoint and the provider, and the active
    lock or sweep reading this call was admitted through as a probe. Reloads the view first (a no-op inside the
    TTL) so a strike written while this call was in flight is not missed. Never raises."""
    if mk.tier != "platform":
        return
    try:
        await capacity_view.load()
        cleared = False
        # A free route's 2xx says nothing about the balance: it clears only its endpoint's own row.
        for lock in capacity_view.locks(mk.provider, mk.endpoint_id, keyslots.capacity_slot(mk.key_slot),
                                        metered=capacity_marks.spends_balance(mk.cost_type)):
            if lock.is_active() and lock.lock_id != mk.probe_lock_id:
                continue
            if await capacity_marks.clear(lock.key, lock_id=mk.probe_lock_id):
                cleared = True
                if lock.is_active():
                    capacity_events.emit(
                        "lock_cleared", provider=mk.provider, slot=keyslots.capacity_slot(mk.key_slot),
                        endpoint_id=mk.endpoint_id, key=lock.key, lock_id=lock.lock_id, via="probe",
                        locked_s=int((_utcnow_naive() - (lock.opened_at or lock.first_signal_at))
                                     .total_seconds()))
        account = keyslots.capacity_key(mk.provider, mk.key_slot)
        if ((mk.probe_lock_id or "").startswith(capacity_marks.SWEEP_PROBE)
                and await capacity_marks.clear_sweep_state(account, probe_id=mk.probe_lock_id)):
            cleared = True
            capacity_events.emit("lock_cleared", provider=mk.provider,
                                 slot=keyslots.capacity_slot(mk.key_slot),
                                 endpoint_id=mk.endpoint_id, key=account, via="sweep_probe")
        if cleared:
            capacity_view.invalidate()
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.getLogger("treg.capacity").warning("capacity recovery handling failed", exc_info=True)


async def _record_first_call(org_id: int) -> None:
    """Set Org.first_call_at once — the metric that decides whether a marketing channel is real (see
    docs/context/architecture/ads-conversions.md). A CONDITIONAL UPDATE, not read-then-write: concurrent first
    calls would both see NULL and both fire. Set for EVERY org (it is a product metric in its own
    right); adsconv.queue() itself no-ops for orgs with no ad_gclid, so the conversion side stays
    ad-attributed-only.

    Runs on its OWN session, same reason as _platform_settle: this fires after the response is built,
    while the request's `db` may still be mid-settlement (or mid-rollback from one), and a commit or
    rollback issued here would land on THAT transaction instead of this one. Never raises — a metric
    write must not turn a working proxied call into a 500."""
    try:
        async with session_maker() as db:
            result = await db.execute(
                update(Org)
                .where(Org.id == org_id, Org.first_call_at.is_(None))
                .values(first_call_at=_utcnow_naive())  # naive UTC — asyncpg rejects tz-aware here
            )
            if result.rowcount:
                org_row = await db.get(Org, org_id)
                if org_row is not None:
                    await adsconv.queue(db, org_row, adsconv.ACTION_FIRST_CALL)
                await db.commit()
    except Exception:
        logging.getLogger("treg.adsconv").error(
            "first_call_at update/queue failed for org %s", org_id, exc_info=True)
