"""Server-side product analytics and fault capture (PostHog) — bounded, droppable.

Same discipline as audit.py (rule #2: never block a proxied response), but the sink is
PostHog's /batch/ endpoint instead of the DB. Losing an event here costs a chart, never
money or a response, so every failure mode is a drop: queue full → drop newest, POST
fails → drop the batch, no running loop → drop the event. `capture()` is synchronous and
never raises — call sites stay one line and can sit inside the Stripe webhook handler
(where an exception would 500 and make Stripe retry a payment that already credited).

Gate: an empty `posthog_key` turns the whole module off — self-hosted instances send
nothing, and the test suite (no key set) stays inert. The key is the same PUBLIC ingestion
key the browser uses; /batch/ accepts it.

Unlike audit.py there is no semaphore: that cap exists to protect the shared DB pool,
which HTTP traffic to PostHog never touches. One flusher task micro-batches the queue
(<= _BATCH_MAX per POST, at most every _FLUSH_INTERVAL_S).

Server faults share this intentionally lossy pipe. A root logging handler mirrors ERROR+
records into PostHog's Error Tracking `$exception` event; Uvicorn's error logger gets the
same handler because its default configuration stops propagation before root. Fault payloads
contain only exception type + a short message — never frames, locals, request bodies, or a
user identity. Losing a fault costs an alert, never the availability of the server reporting it.

Repeats are ROLLED UP, not rate-limited: one event per `(fault type, site)` per
`_FAULT_WINDOW_S`, and every event carries `fault_occurrences`, so `sum(fault_occurrences)`
is the true count even though PostHog's issue list counts events. A rate limit would trade
that number away — this bounds cost by key CARDINALITY instead, which the code bounds, so
volume stops mattering and no key can silence another. Faults yield to product analytics only
when the shared queue is actually backing up (`_FAULT_QUEUE_SHARE`), which is the congestion
this pipe was ever at risk from.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import random
from collections import OrderedDict
from datetime import datetime, timezone
from importlib import metadata as _metadata
import logging
import re
import threading
import time

import httpx

from .config import get_settings


def funnel_surface(value: str) -> str:
    """Bound untrusted attribution to product surfaces; never forward URLs or input data."""
    return value if isinstance(value, str) and value in {"arena", "leaderboard", "benchmark", "app", "site"} else "unknown"


_queue: list[dict] = []
_MAX_PENDING = 2000        # shed load past this: drop the event rather than grow unbounded
_BATCH_MAX = 500           # events per /batch/ POST
_FLUSH_INTERVAL_S = 2.0    # max staleness before a flush

_flusher: asyncio.Task | None = None
_flush_client: ContextVar[list[httpx.AsyncClient | None] | None] = ContextVar("_flush_client", default=None)

SERVER_DISTINCT_ID = "treg-server"
_SERVER_DISTINCT_ID = SERVER_DISTINCT_ID  # older name, kept for callers
# PostHog bills an event as identified when its distinct_id already has a person, even with person
# processing off. Grouped server events and $exception (always person-processed) give treg-server
# one, so personless server events go out under an id nothing ever person-processes.
_PERSONLESS_SERVER_ID = "treg-server-personless"
_FAULT_VALUE_MAX = 500
_FAULT_WINDOW_S = 300.0    # one event per (fault type, site) per window; the rest are counted
_FAULT_MAX_KEYS = 500      # bound the ledger — it is what caps the cost, so it must be finite
_FAULT_QUEUE_SHARE = 0.5   # faults may fill at most this much of the shared queue
_QUOTA_WINDOW_S = 60.0
_QUOTA_MAX_EXAMPLES = 10


class _QuotaWindow:
    __slots__ = ("opened", "admissions", "target_count", "examples", "truncated")

    def __init__(self, now: float):
        self.opened = now
        self.admissions = 0
        self.target_count = 0
        self.examples: dict[tuple[int, str], None] = {}
        self.truncated = False


_quota_lock = threading.Lock()
_quota_window: _QuotaWindow | None = None


class _FaultWindow:
    """One `(fault type, site)` key's current rollup window.

    `pending` is what happened after the window's one reported event. It leaves on a timer
    (`_emit_fault_summaries`), not on the back of the next occurrence — a storm that stops, or a
    process that restarts mid-incident, would otherwise take the count with it.

    `fault` is fixed at construction and never updated. PostHog fingerprints on exception type +
    VALUE, so a summary carrying a later occurrence's message lands in a different issue from the
    event it is summarising, and `sum(fault_occurrences)` silently splits — under-reporting for
    anyone filtering by issue, which is how you actually read Error Tracking. The cost is that a
    window reports its first message rather than its latest; that is what fingerprint stability
    buys, and occurrences of the key's other messages are counted under it.
    """

    __slots__ = ("opened", "pending", "fault")

    def __init__(self, now: float, fault: tuple[str, str, str, str | None]):
        self.opened = now
        self.pending = 0
        self.fault = fault


_fault_lock = threading.Lock()
_fault_windows: OrderedDict[tuple[str, str], _FaultWindow] = OrderedDict()
_fault_capture_active = threading.local()

_handler_lock = threading.Lock()
_installed_fault_handler: FaultCaptureHandler | None = None
_installed_fault_handler_users = 0


def enabled() -> bool:
    """Empty posthog_key = OFF (self-hosters and tests send nothing)."""
    return bool(get_settings().posthog_key)


def sample_weight(percent: float, key: str | None = None) -> float | None:
    """Keep an event with probability `percent`: None drops it, else the `sample_weight` it carries
    so that summing the property estimates the true count. Events sharing a `key` share one draw."""
    if percent >= 100:
        return 1.0
    draw = random.random() if key is None else int(hashlib.sha256(key.encode()).hexdigest()[:13], 16) / 16**13
    if percent <= 0 or draw * 100 >= percent:
        return None
    return 100 / percent


async def flag_variant(key: str, distinct_id: str, timeout_s: float = 0.8) -> str | None:
    """The variant PostHog's flag service serves `distinct_id` for the multivariate flag `key`.
    None when analytics is off, the flag is off for them, or the service does not answer within
    `timeout_s`; callers then show their default and record no exposure."""
    if not enabled():
        return None
    s = get_settings()
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            r = await client.post(f"{s.posthog_host.rstrip('/')}/flags/?v=2", json={
                "api_key": s.posthog_key, "distinct_id": distinct_id, "flag_keys_to_evaluate": [key]})
        flag = (r.json().get("flags") or {}).get(key) or {}
    except Exception:  # noqa: BLE001 - a flag that cannot be read is a flag that is off
        return None
    return flag.get("variant") if flag.get("enabled") and isinstance(flag.get("variant"), str) else None


# Commit variables the common hosts and CI systems export, checked in this order when TREG_BUILD is
# empty. A generic list on purpose: the point is that every event says which code produced it.
_COMMIT_ENV_NAMES = ("SOURCE_COMMIT", "GIT_COMMIT", "RENDER_GIT_COMMIT", "HEROKU_SLUG_COMMIT",
                     "VERCEL_GIT_COMMIT_SHA", "GITHUB_SHA")
_PERSON_EVENTS = frozenset({"signup_completed", "topup_started", "topup_completed", "org_renamed"})
_EMAIL_ATOM = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
_EMAIL_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_PERSON_EMAIL_RE = re.compile(rf"{_EMAIL_ATOM}(?:\.{_EMAIL_ATOM})*@{_EMAIL_LABEL}(?:\.{_EMAIL_LABEL})+")
_INTERNAL_EMAIL_SUFFIX = ".treg.local"


def _person_email(distinct_id: str) -> str | None:
    if not isinstance(distinct_id, str):
        return None
    normalized = distinct_id.strip().lower()
    local, at, domain = normalized.rpartition("@")
    if not at:
        return None
    domain = domain.rstrip(".")
    candidate = f"{local}@{domain}"
    if domain.endswith(_INTERNAL_EMAIL_SUFFIX) or _PERSON_EMAIL_RE.fullmatch(candidate) is None:
        return None
    return candidate


def build_id() -> str:
    """Which code produced an event: TREG_BUILD, else the host's commit variable, else the package
    version. Analyses filter on it so a property that did not exist before a deploy is never read
    as a value of that property (a null from an older build looks like a state otherwise)."""
    explicit = get_settings().build.strip()
    if explicit:
        return explicit[:40]
    for name in _COMMIT_ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            return value[:40]
    try:
        return "v" + _metadata.version("tools-registry")
    except _metadata.PackageNotFoundError:
        return "unknown"


def archive_config_id() -> str:
    """A short digest of the archive settings that change what a call does (mode, serving
    allowlist and percentage, repeat price, age ceilings, body storage, change observation).
    Two events with the same `archive_config` were produced under the same cache configuration;
    a configuration-only deploy changes it without changing `build`."""
    s = get_settings()
    material = {
        "mode": s.archive_mode,
        "serve_endpoints": s.archive_serve_endpoints,
        "serve_percent": s.archive_serve_percent,
        "repeat_price_percent": s.archive_hit_repeat_price_percent,
        "serve_max_age_s": s.archive_serve_max_age_s,
        "body_write": s.archive_body_write,
        "body_compress": s.archive_body_compress,
        "body_read_lookup": s.archive_body_read_lookup,
        "body_read_result": s.archive_body_read_result,
        "body_read_terminal": s.archive_body_read_terminal,
        "change_observation": s.archive_change_observation_enabled,
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()[:12]


def capture(distinct_id: str, event: str, properties: dict | None = None,
            *, groups: dict[str, str] | None = None) -> None:
    """Queue one event. Synchronous, non-blocking, never raises.

    `groups` lands as $groups (e.g. {"team": org_slug}) so server events aggregate on the
    same PostHog group the browser stamps via posthog.group('team', slug). Every event also
    carries `build` and `archive_config` (see build_id / archive_config_id) so a query can be
    bounded to one code version or one cache configuration.
    """
    try:
        if not enabled() or len(_queue) >= _MAX_PENDING:
            return
        props = dict(properties or {})
        if groups:
            props["$groups"] = groups
        props["$lib"] = "treg-server"
        # PostHog /batch/ defaults person processing on, drops $groups when it is off, and GeoIPs the sender IP.
        person = event in _PERSON_EVENTS or bool(groups)
        props.setdefault("$process_person_profile", person)
        props.setdefault("$geoip_disable", True)
        if (distinct_id == SERVER_DISTINCT_ID and event != "$exception"
                and props["$process_person_profile"] is not True):
            distinct_id = _PERSONLESS_SERVER_ID
        # PostHog does not infer person.properties.email from distinct_id; stamp $set.email on person-processed events.
        if props.get("$process_person_profile") is True:
            person_email = _person_email(distinct_id)
            if person_email is not None:
                person_set = dict(props["$set"]) if isinstance(props.get("$set"), dict) else {}
                person_set.setdefault("email", person_email)
                props["$set"] = person_set
        props.setdefault("build", build_id())
        props.setdefault("archive_config", archive_config_id())
        _queue.append({
            "event": event,
            "distinct_id": distinct_id,
            "properties": props,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        _ensure_flusher()
    except Exception:  # noqa: BLE001 — analytics must never surface into a caller's path
        pass


def relay(distinct_id: str, event: str, properties: dict, *, timestamp: str,
          uuid: str | None = None) -> None:
    """Queue one event a CLI sent through `/cli/events`. Unlike `capture` it carries no server build
    or archive configuration: the event describes the client. `uuid` lets PostHog drop a resend."""
    try:
        if not enabled() or len(_queue) >= _MAX_PENDING:
            return
        item = {"event": event, "distinct_id": distinct_id,
                "properties": {**properties, "$lib": "treg-cli"}, "timestamp": timestamp}
        if uuid:
            item["uuid"] = uuid
        _queue.append(item)
        _ensure_flusher()
    except Exception:  # noqa: BLE001 - analytics must never surface into a caller's path
        pass


def capture_quota_fail_open(targets: tuple[tuple[int, str], ...]) -> None:
    """Count one logical admission of trusted canonical targets; never block on I/O or raise."""
    global _quota_window
    try:
        if not targets or not enabled():
            return
        with _quota_lock:
            if _quota_window is None:
                _quota_window = _QuotaWindow(time.monotonic())
            _quota_window.admissions += 1
            _quota_window.target_count += len(targets)
            for target in targets:
                if target in _quota_window.examples:
                    continue
                if len(_quota_window.examples) < _QUOTA_MAX_EXAMPLES:
                    _quota_window.examples[target] = None
                else:
                    _quota_window.truncated = True
        _ensure_flusher()
    except Exception:  # noqa: BLE001 — observation cannot change a permitted call
        pass


def _quota_summary_pending() -> bool:
    with _quota_lock:
        return _quota_window is not None


def _emit_quota_summary(*, force: bool = False) -> None:
    global _quota_window
    with _quota_lock:
        window = _quota_window
        if window is None or (not force and time.monotonic() - window.opened < _QUOTA_WINDOW_S):
            return
        _quota_window = None
    capture(SERVER_DISTINCT_ID, "org_endpoint_quota_fail_open", {
        "admissions": window.admissions,
        "target_count": window.target_count,
        "target_examples": [
            {"org_id": org_id, "endpoint_id": endpoint_id} for org_id, endpoint_id in window.examples
        ],
        "targets_truncated": window.truncated,
    })


def capture_service_started(role: str) -> None:
    """One event per process start, from the lifespan: the moment a build or a cache configuration
    began serving. Queried next to `tool_called.build` / `archive_config`, it dates every change
    in the data without anyone having to remember a deploy time."""
    s = get_settings()
    served = [item for item in s.archive_serve_endpoints.split(",") if item.strip()]
    capture("treg-server", "service_started", {
        "role": role,
        "archive_mode": s.archive_mode,
        "archive_serve_percent": s.archive_serve_percent,
        "archive_serve_entries": len(served),
        "archive_hit_repeat_price_percent": s.archive_hit_repeat_price_percent,
        "archive_body_write": s.archive_body_write,
        "archive_body_compress": s.archive_body_compress,
        "archive_body_read_lookup": s.archive_body_read_lookup,
        "archive_body_read_result": s.archive_body_read_result,
        "archive_body_read_terminal": s.archive_body_read_terminal,
    })


def _fault_properties(fault: tuple[str, str, str, str | None], occurrences: int) -> dict:
    """The `$exception` payload. `occurrences` is how many faults THIS event stands for, so
    summing it across events recovers the true count that the issue list cannot show."""
    fault_type, value, component, logger = fault
    properties: dict = {
        "$exception_list": [{
            "type": fault_type,
            "value": value,
            "mechanism": {"handled": False},
        }],
        "component": component,
        "fault_type": fault_type,
        "fault_occurrences": occurrences,
    }
    if logger:
        properties["logger"] = logger
    return properties


def _note_fault(key: tuple[str, str], fault: tuple[str, str, str, str | None],
                *, congested: bool) -> bool:
    """Record one occurrence. True = report it now, False = it is counted and rides a summary."""
    now = time.monotonic()
    with _fault_lock:
        window = _fault_windows.get(key)
        if window is None or now - window.opened >= _FAULT_WINDOW_S:
            window = _fault_windows[key] = _FaultWindow(now, fault)
            _fault_windows.move_to_end(key)
            while len(_fault_windows) > _FAULT_MAX_KEYS:
                # Evict the oldest window that is NOT holding a count. Evicting one that is would
                # discard occurrences nobody has reported.
                # If every key holds one, the ledger runs over until the next sweep clears them.
                # `k != key` because the window just opened is the only clean one in that case, and
                # evicting it means this key is never in the ledger, so every occurrence opens and
                # loses a window and reports individually — no rollup at all, precisely during the
                # broad storm the cap exists for.
                stale = next((k for k, w in _fault_windows.items()
                              if not w.pending and k != key), None)
                if stale is None:
                    break
                del _fault_windows[stale]
            if not congested:
                return True
        _fault_windows.move_to_end(key)
        window.pending += 1
        return False


def _fault_summaries_pending() -> bool:
    with _fault_lock:
        return any(window.pending for window in _fault_windows.values())


def _emit_fault_summaries(*, force: bool = False) -> None:
    """Queue one event per window whose time is up, carrying everything it counted."""
    now = time.monotonic()
    due = []
    with _fault_lock:
        for window in _fault_windows.values():
            if window.pending and (force or now - window.opened >= _FAULT_WINDOW_S):
                due.append((window.fault, window.pending))
                window.pending, window.opened = 0, now
    for fault, occurrences in due:
        capture(_SERVER_DISTINCT_ID, "$exception", _fault_properties(fault, occurrences))


def capture_fault(exc: BaseException | None = None, *, component: str,
                  fault_type: str | None = None, logger: str | None = None,
                  value: str | None = None) -> None:
    """Queue a secret-minimal PostHog Error Tracking event. Never raises or touches the DB."""
    if getattr(_fault_capture_active, "active", False):
        return
    _fault_capture_active.active = True
    try:
        if not enabled():
            return
        resolved_type = fault_type or (type(exc).__name__ if exc is not None else logger)
        resolved_type = resolved_type or "ServerFault"
        resolved_value = value or (str(exc) if exc is not None else resolved_type)
        # Query injection puts credentials in URLs, and exception strings (notably httpx's)
        # can include the full request URL. Redact before truncation so no partial key survives.
        resolved_value = re.sub(r"\?\S*", "?[redacted]", resolved_value)
        fault = (resolved_type, resolved_value[:_FAULT_VALUE_MAX], component, logger)
        if not _note_fault((resolved_type, logger or component), fault,
                           congested=len(_queue) >= _MAX_PENDING * _FAULT_QUEUE_SHARE):
            _ensure_flusher()  # nothing was queued, so nothing else would start the sweeper
            return
        capture(_SERVER_DISTINCT_ID, "$exception", _fault_properties(fault, 1))
    except Exception:  # noqa: BLE001 — reporting a fault must never become another fault
        pass
    finally:
        _fault_capture_active.active = False


class FaultCaptureHandler(logging.Handler):
    """Mirror ERROR+ logs to `capture_fault` without participating in logging failures."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name == __name__ or record.name.startswith(f"{__name__}."):
                return
            # The same instance is on root and uvicorn.error. Custom log configs may propagate
            # Uvicorn records to both, so stamp the record before either path can duplicate it.
            if getattr(record, "_treg_fault_capture_seen", False):
                return
            record._treg_fault_capture_seen = True
            exc = record.exc_info[1] if record.exc_info else None
            capture_fault(
                exc if isinstance(exc, BaseException) else None,
                component="asgi" if record.name == "uvicorn.error" and exc else "logging",
                fault_type=type(exc).__name__ if isinstance(exc, BaseException) else record.name,
                logger=record.name,
                # A bare log message can contain request data. Without exc_info, use the
                # logger identity for grouping instead of forwarding formatted arguments.
                value=None if exc else record.name,
            )
        except Exception:  # noqa: BLE001 — Handler.emit must never escape into its caller
            pass


def install_fault_handler() -> FaultCaptureHandler | None:
    """Install during server lifespan only. Empty posthog_key leaves logging untouched."""
    global _installed_fault_handler, _installed_fault_handler_users
    if not enabled():
        return None
    with _handler_lock:
        if _installed_fault_handler is None:
            _installed_fault_handler = FaultCaptureHandler()
            logging.getLogger().addHandler(_installed_fault_handler)
            # Uvicorn's default `uvicorn` parent has propagate=False, before root.
            logging.getLogger("uvicorn.error").addHandler(_installed_fault_handler)
        _installed_fault_handler_users += 1
        return _installed_fault_handler


def remove_fault_handler(handler: FaultCaptureHandler | None) -> None:
    """Undo one lifespan's installation; safe for disabled or overlapping lifespans."""
    global _installed_fault_handler, _installed_fault_handler_users
    if handler is None:
        return
    with _handler_lock:
        if handler is not _installed_fault_handler:
            return
        _installed_fault_handler_users -= 1
        if _installed_fault_handler_users > 0:
            return
        logging.getLogger().removeHandler(handler)
        logging.getLogger("uvicorn.error").removeHandler(handler)
        _installed_fault_handler = None
        _installed_fault_handler_users = 0


def _ensure_flusher() -> None:
    """Start (or restart) the flusher on the CURRENT loop. No loop → drop-by-doing-nothing:
    the event stays queued and the next capture from a loop context picks it up."""
    global _flusher
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _flusher is None or _flusher.done() or _flusher.get_loop() is not loop:
        _flusher = loop.create_task(_flush_loop())


@asynccontextmanager
async def _flush_scope():
    box: list[httpx.AsyncClient | None] = [None]
    token = _flush_client.set(box)
    try:
        yield
    finally:
        _flush_client.reset(token)
        if box[0] is not None:
            try:
                await box[0].aclose()
            except Exception:  # noqa: BLE001
                pass


async def _flush_loop() -> None:
    from .infra import provider_call_minutes  # lazy: it imports this module

    async with _flush_scope():
        while _queue or _fault_summaries_pending() or _quota_summary_pending() or provider_call_minutes.pending():
            await asyncio.sleep(_FLUSH_INTERVAL_S)
            _emit_fault_summaries()
            _emit_quota_summary()
            provider_call_minutes.emit()
            while _queue:
                batch, _queue[:_BATCH_MAX] = _queue[:_BATCH_MAX], []
                try:
                    await _send(batch)
                except Exception:  # noqa: BLE001 - a failed batch is dropped, the loop survives
                    pass


async def _send(batch: list[dict]) -> None:
    from .infra import call_event_quota, provider_call_minutes  # lazy: they import this module

    provider_call_minutes.count(batch)
    batch = await call_event_quota.select(batch)
    if batch:
        await _post(batch)


async def _post(batch: list[dict]) -> None:
    s = get_settings()
    url = f"{s.posthog_host.rstrip('/')}/batch/"
    payload = {"api_key": s.posthog_key, "batch": batch}
    try:
        box = _flush_client.get()
        if box is not None:
            if box[0] is None:
                box[0] = httpx.AsyncClient(timeout=10)
            await box[0].post(url, json=payload)
        else:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json=payload)
    except Exception:  # noqa: BLE001 - a PostHog hiccup costs this batch, nothing else
        pass


async def drain() -> None:
    """Best-effort flush of whatever is queued (shutdown / tests). One attempt per batch.

    Sweeps the fault windows first, unconditionally: a restart mid-incident is exactly when the
    counts nobody has reported yet are worth the most, and after this there is no later.
    """
    from .infra import provider_call_minutes  # lazy: it imports this module

    global _flusher
    _emit_fault_summaries(force=True)
    _emit_quota_summary(force=True)
    if _flusher is not None and not _flusher.done():
        _flusher.cancel()
        try:
            await _flusher
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    _flusher = None
    async with _flush_scope():
        while _queue or provider_call_minutes.pending():
            if not _queue:  # every call is counted: send the minutes they made
                provider_call_minutes.emit(force=True)
            batch, _queue[:_BATCH_MAX] = _queue[:_BATCH_MAX], []
            try:
                await _send(batch)
            except Exception:  # noqa: BLE001 - drain runs in lifespan shutdown; never mask teardown
                pass
