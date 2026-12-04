"""Versioned platform responses, result admission, adaptive TTL and cache serving.

History and cache share exact provider bytes but have different eligibility rules. Endpoints
with verified hit/miss rules can serve only confirmed useful results; explicit empty results invalidate it. Errors and unknown
results preserve the previous decisive observation without renewing its freshness. Endpoints
without verified hit/miss rules retain the original cache and learning behavior. Response
history and byte deduplication remain independent of result usefulness.

Recording observes every catalog answer the retention policy allows: metered platform calls
(already buffered for the settle) and own-key calls whose body fits the archive's size cap (read
before relaying; larger own-key answers stream untouched and are not recorded). Storage and
SHARING are separate dimensions: the licence decides whether bytes are kept, `sharing()` decides
whose question it is - platform-key answers are public, an own-credential answer is the org's
(or the connection's, on an `own_account` endpoint) and lives under its own scoped cache key,
crossing teams only where the endpoint itself declares `cache.sharing: public`. Own-tool calls
(no catalog entry) are never touched. Async terminal JSON is
mandatory settlement evidence, not cache evidence. This module never changes balances or the
upstream response; the one pricing fact it supplies is whether a metered hit is a REPEAT for the
calling team (`ArchiveKeyOrg`), which the settle prices at `archive_hit_repeat_price_percent`.

Modes: off disables recording and serving; shadow records and learns; serve additionally permits
fresh eligible answers behind the endpoint allowlist ("*" = every endpoint, the default) and
team cohort gate. Background recording is bounded and best-effort. Cache hits do not create new
observations or learning evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import weakref
from datetime import datetime, timedelta, timezone
from typing import Any
from collections import Counter
from collections.abc import Iterable
from urllib.parse import parse_qsl

from .config import get_settings
from . import archive_bodies


MODES = ("off", "shadow", "serve")


def mode() -> str:
    """The archive's runtime mode. Any unrecognized value degrades to "off": a typo in an env var
    must disable the feature, never accidentally enable serving."""
    m = (get_settings().archive_mode or "off").strip().lower()
    return m if m in MODES else "off"


def recording() -> bool:
    return mode() in ("shadow", "serve")


def serving() -> bool:
    return mode() == "serve"


SERVE_ALL = "*"
CAPABILITY_PREFIX = "capability:"


def serve_endpoints() -> set[str]:
    """The serving allowlist, comma-separated: exact endpoint ids, `capability:<prefix>` entries
    (every endpoint whose capability starts with the prefix — a whole family such as
    `capability:people.`), or `*` for every endpoint the policy allows. Empty means nothing
    serves even in serve mode (the operator's rollback lever)."""
    return {value.strip() for value in get_settings().archive_serve_endpoints.split(",")
            if value.strip()}


def serve_ids_only() -> bool:
    """True when the allowlist can be applied as a SQL `IN` on endpoint ids (no `*`, no
    capability entries) — the refresh worker's query shortcut."""
    return not any(v == SERVE_ALL or v.startswith(CAPABILITY_PREFIX) for v in serve_endpoints())


def endpoint_served(endpoint_id: str, capability: str = "") -> bool:
    allowed = serve_endpoints()
    if SERVE_ALL in allowed or endpoint_id in allowed:
        return True
    return any(v.startswith(CAPABILITY_PREFIX) and capability.startswith(v[len(CAPABILITY_PREFIX):])
               and len(v) > len(CAPABILITY_PREFIX) for v in allowed)


def rollout_reason(endpoint_id: str, cohort: str, capability: str = "") -> str:
    if not endpoint_served(endpoint_id, capability):
        return "endpoint_disabled"
    percent = get_settings().archive_serve_percent
    if not 0 < percent <= 100:
        return "rollout_disabled"
    if not cohort:
        return "missing_cohort"
    bucket = int(hashlib.sha256(f"{endpoint_id}:{cohort}".encode()).hexdigest()[:8], 16) % 100
    return "selected" if bucket < percent else "control"


# Eligibility (gates 1 + 2; gate 3 — the tier — is the caller's context and is checked at the
# hook site, where "metered platform call" is already an established fact)

# The catalog's per-entry cache policy values. Absent/unknown ⇒ "forbidden" (see policy()).
CACHE_FORBIDDEN = "forbidden"   # license forbids storing, or nobody has judged it yet
CACHE_TRANSIENT = "transient"   # short-lived cache only; old versions are prunable
CACHE_ARCHIVE = "archive"       # keep versions long-term (public-domain and license-cleared)

_STORABLE = (CACHE_TRANSIENT, CACHE_ARCHIVE)
# Only a DATA read (the catalog's default kind) is ever cached. An `action` changes the world;
# a `utility` is a task-status poll or a model list, where a stored "running" would break every
# poller; an `account` answers about the caller's own account (balance, quota, own profile),
# which is stale the moment it is spent. A missing `kind` is a data read (store.DEFAULT_KIND).
_CACHEABLE_KINDS = ("data",)


def cacheable_kind(entry: dict[str, Any]) -> bool:
    return str(entry.get("kind") or "data").strip().lower() in _CACHEABLE_KINDS


def policy(entry: dict[str, Any] | None) -> str:
    """Gates 1+2 for one catalog entry, returning the effective cache policy.

    `entry` is the endpoint's catalog mapping (the same dict the resolver already holds). Two
    branches are non-negotiable whatever the default says: a missing entry or anything but a
    DATA read (an action, a utility poll, an account query — `_CACHEABLE_KINDS`) is never
    stored, and a JUDGED forbidden (a licence that was read and says no) is always respected.
    An UNJUDGED entry takes `archive_default_policy`, "transient" by default and flippable back to
    "forbidden" by env without a deploy."""
    if not entry:
        return CACHE_FORBIDDEN
    if not cacheable_kind(entry):  # gate 1 — only a data read's answer is ever stored
        return CACHE_FORBIDDEN
    declared = entry.get("cache")
    if isinstance(declared, dict):  # provenance form: {mode, license_quote, source_url, checked}
        declared = declared.get("mode")
    if declared in _STORABLE:  # gate 2 — an explicit, judged license decision
        return str(declared)
    if declared == CACHE_FORBIDDEN:  # judged and refused — always respected
        return CACHE_FORBIDDEN
    default = (get_settings().archive_default_policy or "").strip().lower()
    return CACHE_TRANSIENT if default == CACHE_TRANSIENT else CACHE_FORBIDDEN


def storable(entry: dict[str, Any] | None) -> bool:
    return policy(entry) in _STORABLE


def markable(entry: dict[str, Any] | None, endpoint_id: str) -> bool:
    """Whether a paid call on this endpoint marks the team's question (`ArchiveKeyOrg`): only
    where a hit can happen, a storable endpoint on the serving allowlist. A mark only ever
    changes the price of a hit."""
    return storable(entry) and endpoint_served(
        endpoint_id, str((entry or {}).get("capability") or ""))


# Sharing: whose question is it? (orthogonal to the licence, which says whether bytes are kept)

SHARING_PUBLIC = "public"          # the same answer for everyone: treg's platform key asked
SHARING_ORG = "org"                # an org's own credential asked a question anyone could ask
SHARING_CONNECTION = "connection"  # the answer IS about the credential's account


def declared_sharing(entry: dict[str, Any] | None) -> str | None:
    """`cache.sharing` as written on the ENDPOINT (the store refuses it on a provider header):
    the one way an own-credential answer may be served to other teams."""
    declared = (entry or {}).get("cache")
    if isinstance(declared, dict) and declared.get("sharing") == SHARING_PUBLIC:
        return SHARING_PUBLIC
    return None


def sharing(entry: dict[str, Any] | None, *, own_credential: bool) -> str:
    """How far an answer to this entry may travel, given who asked.

    A platform-key answer is public: treg asked, and one team's fetch may warm another's hit.
    With the ORG's OWN credential (an API key or an OAuth token, metered or not): on an
    `own_account` endpoint the answer is about that credential's account and is scoped to the
    CONNECTION (org + the bound secrets) - two Google accounts in one team never see each
    other's sites; on an `any_account` endpoint it is a question anyone could ask, scoped to the
    ORG by default and public only where the endpoint declares `cache.sharing: public`.
    "The vendor allows storage" never implies "the answer does not depend on who asked"."""
    if not own_credential:
        return SHARING_PUBLIC
    if (entry or {}).get("scope") == "own_account":
        return SHARING_CONNECTION
    return declared_sharing(entry) or SHARING_ORG


def scope_tags(share: str, org_id: int | None, secret_ids) -> list[str]:
    """The cache-key scopes a caller consults, most specific first: a connection-scoped caller
    sees only its connection's history; an org-scoped caller its org's, then the public answer
    (a platform-key fetch may serve an own-key caller); a public caller only the public one.
    The first tag is where this caller's own answer is recorded."""
    if share == SHARING_CONNECTION:
        ids = "+".join(sorted(str(i) for i in (secret_ids or ())))
        return [f"conn:{org_id}:{ids}"]
    if share == SHARING_ORG:
        return [f"org:{org_id}", ""]
    return [""]


def cache_key(
    method: str,
    endpoint_id: str,
    upstream_url: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    scope: str = "",
) -> str:
    """One deterministic key per logical request: sha256 over the canonical request shape.

    `scope` (see `scope_tags`) folds WHOSE question it is into the key when the answer is not
    public: an org's or a connection's history lives under its own key, so it can never be
    served to anyone else, and its timer learns from its own answers only. Public keys ("")
    hash exactly as before this field existed.

    Canonical means: uppercased method, the catalog endpoint id (so a provider's URL reshuffle
    starts a fresh history instead of poisoning the old one), the URL with its query pairs
    SORTED (param order is transport noise, not meaning), a hash of the body bytes, and the few
    caller headers that can change a vendor's answer (Accept, Accept-Language) — everything else
    (auth, cookies, tracing, encodings) is excluded by the allow-list below: headers vary per
    caller/hop without changing what the vendor computes, and keying on them would shatter one
    logical answer into many dead entries. Credentials never appear at all — injection happens
    after the key is taken.

    POST bodies hash canonically when they parse as JSON (sorted keys, separators pinned), raw
    otherwise: two JSON bodies that differ only in key order are the same question.
    """
    base, _, query = upstream_url.partition("?")
    pairs = sorted(parse_qsl(query, keep_blank_values=True))
    kept_headers = sorted(
        (k.lower(), v.strip())
        for k, v in (headers or {}).items()
        if k.lower() in ("accept", "accept-language") and v.strip()
    )
    material = json.dumps(
        {
            "m": method.upper(),
            "e": endpoint_id,
            "u": base,
            "q": pairs,
            "b": _body_digest(body),
            "h": kept_headers,
            **({"s": scope} if scope else {}),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _body_digest(body: bytes | None) -> str:
    if not body:
        return ""
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return hashlib.sha256(body).hexdigest()
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


_REQUEST_BODY_OMITTED = b"\x00treg:request-body-omitted\x00"


def _request_body_to_keep(caller_body: bytes) -> bytes | None:
    """What `ArchiveKey.req_body` holds for a request body: the bytes, or, over
    `archive_max_request_body_bytes`, a marker with only their sha256 and size. A body that
    itself starts with the marker's prefix is never kept as bytes, so a stored value with that
    prefix is always a marker."""
    if not caller_body:
        return None
    if (len(caller_body) <= get_settings().archive_max_request_body_bytes
            and not caller_body.startswith(_REQUEST_BODY_OMITTED)):
        return caller_body
    return _REQUEST_BODY_OMITTED + json.dumps(
        {"sha256": hashlib.sha256(caller_body).hexdigest(), "size_bytes": len(caller_body)},
        sort_keys=True, separators=(",", ":")).encode()


def stored_request_body(req_body: bytes | None) -> tuple[bytes | None, dict | None]:
    """Read `ArchiveKey.req_body`: `(bytes, None)` for a kept body, `(None, None)` for a request
    without one, `(None, {"sha256", "size_bytes"})` for a body over the limit, whose bytes are not
    on file. A marker that cannot be read still reports omitted, with both values None: the
    readers must never take it for the request's body."""
    if not req_body:
        return None, None
    if not req_body.startswith(_REQUEST_BODY_OMITTED):
        return req_body, None
    omitted = {"sha256": None, "size_bytes": None}
    try:
        parsed = json.loads(req_body[len(_REQUEST_BODY_OMITTED):])
        if isinstance(parsed.get("sha256"), str) and isinstance(parsed.get("size_bytes"), int):
            omitted = {"sha256": parsed["sha256"], "size_bytes": parsed["size_bytes"]}
    except (ValueError, UnicodeDecodeError, AttributeError, RecursionError):
        pass
    return None, omitted


# Body compression (zlib, stdlib). JSON bodies compress several-fold at a speed far above the
# write path's rate, so the cost is invisible. The exact ORIGINAL bytes come back on every read:
# hashes, dedup, and the verbatim-relay promise all operate on raw bytes only.

_COMPRESS_MIN_BYTES = 256  # below this, zlib overhead can exceed the win — store raw


def _pack(body: bytes) -> tuple[bytes, str | None]:
    """(stored_bytes, encoding): zlib-compressed when it actually shrinks, else raw with None."""
    if len(body) < _COMPRESS_MIN_BYTES:
        return body, None
    import zlib
    packed = zlib.compress(body, 6)
    return (packed, "zlib") if len(packed) < len(body) else (body, None)


def _unpack(body: bytes | None, enc: str | None) -> bytes | None:
    if body is None or not enc:
        return body
    import zlib
    return zlib.decompress(body)


def content_hash(body: bytes) -> str:
    """The stored body's identity, for deduplication across versions: same bytes, one blob.
    (Change DETECTION will strip noisy fields before comparing — that arrives with the learner in
    a later PR and never alters what is stored: bytes are kept verbatim, always.)"""
    return hashlib.sha256(body).hexdigest()


# The recorder - fire-and-forget, audit's discipline: bounded, swallowed, drainable.
# A recording hiccup must NEVER surface into a call's result, and a burst must never OOM the
# server. Unlike audit there is no shed-counter subtlety: a dropped snapshot is one lost sample
# in a statistics stream that the next identical call re-supplies.

# Losing a recording is ERROR, not WARNING: the fault handler starts at ERROR, so anything below it
# reaches stdout and nowhere else. Degradations that cost nothing (a lookup miss serving live, a
# retried pass) stay at WARNING — the line is whether data was actually lost.
_log = logging.getLogger("treg.archive")
_pending: set[asyncio.Task] = set()
_MAX_PENDING = 512
# Memory bound: each pending task holds its body bytes in a closure, so the task cap alone allows
# gigabytes in the worst case. This cap sheds recordings when total pending body bytes exceeds the
# threshold, BEFORE the task count would shed them.
_MAX_PENDING_BYTES = 256 * 1024 * 1024
_pending_bytes = 0
# At most this many recordings TOUCH THE DATABASE at once (audit's discipline, and its exact
# loop-bound pattern). Without it a traffic burst puts hundreds of concurrent short sessions in
# front of the pool. Queued recordings wait INSIDE their task; the caller's response left long ago
# either way. Every slot here is paid per process and again at every deploy against the database's
# connection ceiling, and a recording is one INSERT of a body that is already in memory.
_MAX_CONCURRENT_WRITES = 2

_sem: asyncio.Semaphore | None = None
_sem_loop = None
_key_locks: weakref.WeakValueDictionary[str, asyncio.Lock] | None = None
_key_locks_loop = None


def _get_sem() -> asyncio.Semaphore:
    """A semaphore bound to the CURRENT running loop (recreated if the loop changed — tests)."""
    global _sem, _sem_loop
    loop = asyncio.get_running_loop()
    if _sem is None or _sem_loop is not loop:
        _sem = asyncio.Semaphore(_MAX_CONCURRENT_WRITES)
        _sem_loop = loop
    return _sem


def _get_key_lock(key_hash: str) -> asyncio.Lock:
    """Exact per-key serialization without retaining inactive keys forever."""
    global _key_locks, _key_locks_loop
    loop = asyncio.get_running_loop()
    if _key_locks is None or _key_locks_loop is not loop:
        _key_locks = weakref.WeakValueDictionary()
        _key_locks_loop = loop
    lock = _key_locks.get(key_hash)
    if lock is None:
        lock = asyncio.Lock()
        _key_locks[key_hash] = lock
    return lock


# A recording is best-effort by contract (audit's discipline: shed, never wedge). A database that
# does not answer in this window — a lock, a stuck pool slot, a dying connection — costs ONE
# dropped sample, which the next identical call re-supplies; it must never hold drain(), a test,
# or a shutdown hostage.
_STORE_TIMEOUT_S = 30
_CHANGE_TIMEOUT_S = 3
change_outcomes: Counter[str] = Counter()


def _utcnow() -> datetime:
    # Naive UTC, matching every models.py datetime column (see models._now).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def key_url(upstream_url: str, query_items: list[tuple[str, str]], exclude: set[str]) -> str:
    """The URL as the vendor effectively sees it, before credential injection: the resolved
    upstream (fixed query included) plus the caller's forwarded params — minus `exclude`, the
    resolution-consumed names the relay drops. Order does not matter; cache_key sorts."""
    from urllib.parse import urlencode
    q = urlencode([(k, v) for k, v in query_items if k not in exclude])
    if not q:
        return upstream_url
    return f"{upstream_url}&{q}" if "?" in upstream_url else f"{upstream_url}?{q}"


def _write_plan(endpoint_id: str, body: bytes, origin: str) -> archive_bodies.WritePlan:
    from .domain.catalog import store as catalog_store
    keep = ((origin == "async_terminal" or storable(catalog_store.load().by_id.get(endpoint_id)))
            and len(body) <= get_settings().archive_max_body_bytes)
    return archive_bodies.WritePlan(get_settings().archive_body_write if keep else None,
                                    reason=None if keep else "policy_or_size")


def record(
    *,
    method: str,
    endpoint_id: str,
    provider: str,
    url: str,
    caller_body: bytes,
    headers: dict[str, str],
    status_code: int,
    media_type: str,
    body: bytes,
    origin: str = "caller",
    observation: archive_bodies.StorageReport | None = None,
    origin_org_id: int | None = None,
    scope: str = "",
    response_headers=None,
) -> tuple[str, str]:
    """Schedule one observation of a catalog answer. Returns immediately; the write runs
    off-request on its own session. Call sites gate on `recording()` and 2xx — this function
    trusts them and never raises. `origin_org_id` names the team whose OWN credential fetched
    the answer (None on treg's platform key) - provenance; `scope` (the first of the caller's
    `scope_tags`) is what actually confines the answer, by keying it.

    Returns `(key_hash, content_hash)` — the identities of the question and of this exact
    answer. They are what the audit row keeps so a call can later be joined back to its stored
    bytes (`/calls/{id}/result`). Computed here rather than in `_store` so they are computed
    ONCE (the store reuses them) and are true whether or not the write lands: a shed recording
    still names the provider's answer. `response_headers` are the provider's; the snapshot keeps
    only the one a v2 row settles its reported charge from, so a hit settles as this answer did."""
    global _pending_bytes
    from .domain.catalog import reported_charge
    from .domain.catalog import store as catalog_store
    try:
        reported = reported_charge.settle_headers(catalog_store.load().by_id.get(endpoint_id),
                                                  response_headers)
    except Exception:  # noqa: BLE001 - recording never raises; an unrecorded figure is unknown
        reported = None
    kh = cache_key(method, endpoint_id, url, caller_body, headers, scope=scope)
    ch = content_hash(body)
    observation = observation or archive_bodies.StorageReport()
    plan = _write_plan(endpoint_id, body, origin)
    if plan.storage in ("both", "r2"):
        rejection = archive_bodies.submit(lambda: _store(
            method=method, endpoint_id=endpoint_id, provider=provider, url=url,
            caller_body=caller_body, headers=headers, status_code=status_code,
            media_type=media_type, body=body, origin=origin, key_hash=kh, body_hash=ch,
            observation=observation, plan=plan, origin_org_id=origin_org_id, scope=scope,
            reported_headers=reported),
            len(body), observation, content_hash=ch)
        if rejection is None:
            return kh, ch
        if rejection != "duplicate":
            # An eligible body rejected by the R2 admission bounds still needs a durable home.
            # Both and R2-only modes use the separately bounded DB queue as their fallback.
            plan = archive_bodies.WritePlan("db", reason=rejection)
        # Duplicates use the existing bounded DB queue and still join prepare's shared upload.
        # A distinct rejected upload preserves its body in DB in either R2 write mode.

    body_len = len(body)
    # Shed on EITHER count OR bytes — whichever bound bites first. The bytes bound prevents OOM
    # when a few large bodies queue while the semaphore is full; the count bound is the legacy
    # backstop for many small bodies (archive_max_body_bytes is 2 MB, so 512 × 2 MB = 1 GB).
    if len(_pending) >= _MAX_PENDING or _pending_bytes + body_len > _MAX_PENDING_BYTES:
        observation.finish(reason="db_queue_full" if len(_pending) >= _MAX_PENDING else "db_bytes_full")
        return kh, ch
    _pending_bytes += body_len
    task = asyncio.create_task(_store(
        method=method, endpoint_id=endpoint_id, provider=provider, url=url,
        caller_body=caller_body, headers=headers, status_code=status_code,
        media_type=media_type, body=body, origin=origin, key_hash=kh, body_hash=ch,
        observation=observation, plan=plan, origin_org_id=origin_org_id, scope=scope,
            reported_headers=reported))
    _pending.add(task)
    # Release bytes AND task when done. NOT redundant with drain()'s own removal: on a running
    # server drain() never fires, and this callback is the only exit from `_pending` — without it
    # the set fills to _MAX_PENDING and record() sheds every recording from then on.
    def done(task):
        _task_done(task, body_len)
        if task.cancelled():
            observation.finish(reason="cancelled")
    task.add_done_callback(done)
    return kh, ch


def _task_done(task: asyncio.Task, body_len: int) -> None:
    """Release the task and its body bytes from the pending budget."""
    global _pending_bytes
    _pending.discard(task)
    _pending_bytes -= body_len


_TERMINAL_TOTAL_S = 28.0
_TERMINAL_UPLOAD_S = 8.0
_TERMINAL_DB_S = 20.0


async def store_terminal_response(
    call_id: str, provider: str, endpoint_id: str, status_code: int, body: bytes,
) -> None:
    """Archive terminal task JSON under the originating call id without fetching linked media."""
    async def persist():
        try:
            async with asyncio.timeout(_TERMINAL_TOTAL_S):
                await _store(
                    method="GET", endpoint_id=endpoint_id, provider=provider,
                    url=f"treg://asynctasks/{call_id}", caller_body=b"", headers={},
                    status_code=status_code, media_type="application/json", body=body,
                    origin="async_terminal", observation=archive_bodies.StorageReport(call_ref=call_id))
        except TimeoutError:
            _log.error("terminal archive total deadline exceeded for %s", call_id)
    task = asyncio.create_task(persist())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # Settlement is already committed. Finish this bounded evidence operation even when
        # the polling request/worker deadline cancels its waiter, then preserve cancellation.
        _log.warning("terminal archive waiter cancelled; finishing bounded evidence for %s", call_id)
        await asyncio.shield(task)
        raise


async def load_terminal_responses(tasks: list[tuple[str, str]]) -> dict[str, bytes]:
    """The archived terminal JSON for each `(call_id, endpoint_id)` that has one. Bytes only,
    verbatim: the caller decides how to read them. Misses are absent from the mapping, never None.
    Looked up by the same key hash `store_terminal_response` wrote under (indexed), not by URL."""
    return {call_id: body for call_id, (_, body) in (await load_terminal_snapshots(tasks)).items()}


async def load_terminal_snapshots(tasks: list[tuple[str, str]], *,
                                  session_factory=None) -> dict[str, tuple[int, bytes]]:
    """`load_terminal_responses` with the status each terminal answer was recorded with, read
    through `session_factory` (the API pool by default) for the metadata and any DB fallback."""
    if not tasks:
        return {}
    from sqlalchemy import select

    from .infra.db import session_maker
    from .models import ArchiveKey, ArchiveSnapshot

    hashes = {cache_key("GET", endpoint_id, f"treg://asynctasks/{call_id}", b"", {}): call_id
              for call_id, endpoint_id in tasks}
    out: dict[str, tuple[int, bytes]] = {}
    async with (session_factory or session_maker)() as s:
        keys = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash.in_(list(hashes))))).scalars().all()
        if not keys:
            return out
        by_key = {k.id: hashes[k.key_hash] for k in keys}
        snaps = (await s.execute(
            select(ArchiveSnapshot).options(*archive_bodies.read_options("terminal")).where(ArchiveSnapshot.key_id.in_(list(by_key)))
            .order_by(ArchiveSnapshot.key_id, ArchiveSnapshot.version.desc()))).scalars().all()
        newest: dict[int, ArchiveSnapshot] = {}
        for snap in snaps:
            newest.setdefault(snap.key_id, snap)
        pointers = {by_key[key_id]: await archive_bodies.pointer(s, snap, "terminal")
                    for key_id, snap in newest.items()}
        statuses = {by_key[key_id]: snap.status_code for key_id, snap in newest.items()}
    semaphore = asyncio.Semaphore(8)
    async def load(call_id, pointer):
        async with semaphore:
            return call_id, await archive_bodies.read(pointer, "terminal",
                                                      session_factory=session_factory)
    return {call_id: (statuses[call_id], body) for call_id, body in await asyncio.gather(
        *(load(call_id, pointer) for call_id, pointer in pointers.items())) if body is not None}


async def drain() -> None:
    """Flush in-flight recordings for shutdown and tests. Each task carries bounded upload,
    write and optional change-analysis stages."""
    await archive_bodies.drain()
    while _pending:
        tasks = list(_pending)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        _pending.difference_update(tasks)
        for r in results:
            if isinstance(r, asyncio.TimeoutError | TimeoutError):
                _log.error("archive recording dropped: database did not answer in %ss",
                           _STORE_TIMEOUT_S)
    global _stat_flush_task
    # The budget starts before taking over the timer's flush: waiting out its endpoint in flight
    # is part of it, not extra.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _STATS_DRAIN_S
    task, _stat_flush_task = _stat_flush_task, None
    if task is not None and not task.done() and task.get_loop() is loop:
        # A flush in flight holds its deltas locally until it commits or puts them back. Waiting
        # for it is bounded by the budget; one still finishing puts its deltas back later and
        # re-arms the timer then.
        task.cancel()
        await asyncio.wait({task}, timeout=max(0.0, deadline - loop.time()))
        if not task.done():
            task.add_done_callback(lambda _: _stat_deltas and _arm_stat_flush())
    _stat_rows.clear()
    while True:
        try:
            await flush_stats(deadline=deadline)
        except Exception:  # noqa: BLE001 - already logged; shutdown must go on
            pass
        remaining = deadline - loop.time()
        if not _stat_deltas or remaining <= 0:
            break
        await asyncio.sleep(min(_STATS_DRAIN_RETRY_S, remaining))
    if _stat_deltas:
        # Still running (refresh_once drains mid-life): the timer tries again. At shutdown the
        # loop cancels it and these counts are lost, which is what the warning records.
        _log.warning("archive running totals: %d endpoint delta(s) not landed by drain",
                     len(_stat_deltas))
        _arm_stat_flush()


# The running totals (ArchiveEndpointStat) are one row per endpoint shared by every team, so a
# per-recording UPDATE queues busy endpoints on that row. Recordings add to an in-process delta
# instead, and one statement per endpoint lands it a few seconds later (and on drain()). A crash
# loses at most that window of a staff report's counts; nothing serves or bills from them.
_STATS_FLUSH_S = 5.0
_stat_deltas: dict[str, dict] = {}
_stat_flush_task: asyncio.Task | None = None
_stat_rows: set[str] = set()  # endpoints whose row this process has seen exist


async def _ensure_stat_row(s, *, endpoint_id: str, provider: str, pol: str) -> None:
    """Create the endpoint's row, zeroed, in the recording's own transaction.

    Team deletion and the pruner subtract from the row directly; a row that only appeared at the
    first flush would drop a subtraction made before it and later count rows already erased. The
    caller marks the endpoint in `_stat_rows` only after its commit: an uncommitted or rolled-back
    row must not let another recording skip this."""
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from .models import ArchiveEndpointStat

    if endpoint_id in _stat_rows:
        return
    exists = (await s.execute(select(ArchiveEndpointStat.endpoint_id).where(
        ArchiveEndpointStat.endpoint_id == endpoint_id))).first() is not None
    if not exists:
        try:
            async with s.begin_nested():
                s.add(ArchiveEndpointStat(endpoint_id=endpoint_id, provider=provider, policy=pol))
        except IntegrityError:  # a concurrent recording created it first
            pass


def _count_stats(*, endpoint_id: str, provider: str, pol: str, new_key: bool,
                 stable_d: int, changed_d: int, kept: bool, size: int, now) -> None:
    """Add one committed recording to its endpoint's pending delta and make sure a flush is due."""
    d = _stat_deltas.setdefault(endpoint_id, {
        "keys": 0, "stable": 0, "changed": 0, "snapshots": 0, "bodies_kept": 0, "kept_bytes": 0})
    d["provider"], d["policy"] = provider, pol
    d["newest_fetch"] = max(now, d.get("newest_fetch") or now)
    d["keys"] += 1 if new_key else 0
    d["stable"] += stable_d
    d["changed"] += changed_d
    d["snapshots"] += 1
    d["bodies_kept"] += 1 if kept else 0
    d["kept_bytes"] += size if kept else 0
    _arm_stat_flush()


def _arm_stat_flush() -> None:
    global _stat_flush_task
    if _stat_flush_task is None or _stat_flush_task.done():
        _stat_flush_task = asyncio.create_task(_flush_stats_soon())


async def _flush_stats_soon() -> None:
    while _stat_deltas:
        await asyncio.sleep(_STATS_FLUSH_S)
        try:
            await flush_stats()
        except Exception:  # noqa: BLE001 - logged in flush_stats; the deltas wait for the next pass
            pass


_STAT_COUNTS = ("keys", "stable", "changed", "snapshots", "bodies_kept", "kept_bytes")
# How long one endpoint's UPDATE may wait for its row before the flush moves on and leaves that
# delta for the next one. Another writer (a flush in another process, the pruner, erasure) is on
# the row; waiting would hold this background connection for as long as it does.
_STATS_LOCK_TIMEOUT_MS = 200
# drain() retries endpoints left busy for at most this long, so a row held past one lock timeout
# still lands before shutdown, and shutdown is never held longer than this.
_STATS_DRAIN_S = 5.0
_STATS_DRAIN_RETRY_S = 0.25
# A cancelled flush waits this long for its endpoint transaction in flight to say whether it
# committed. `lock_timeout` bounds only lock waits; a stalled connection or COMMIT is not bounded
# by the database, so past this the transaction is abandoned and its connection invalidated.
_STATS_CANCEL_WAIT_S = 2.0


def _restore_deltas(deltas: dict[str, dict]) -> None:
    """Put deltas that did not land back, merged with any newer delta for the same endpoint."""
    for endpoint_id, d in deltas.items():
        cur = _stat_deltas.get(endpoint_id)
        if cur is None:
            _stat_deltas[endpoint_id] = d
            continue
        for c in _STAT_COUNTS:
            cur[c] += d[c]
        cur["newest_fetch"] = max(cur["newest_fetch"], d["newest_fetch"])


def _is_lock_timeout(exc: BaseException) -> bool:
    """PostgreSQL cancelled the statement because `lock_timeout` elapsed (asyncpg's
    `LockNotAvailableError`, SQLSTATE 55P03), however SQLAlchemy wrapped it."""
    from sqlalchemy.exc import DBAPIError

    if not isinstance(exc, DBAPIError):
        return False
    origin = exc.orig
    return getattr(origin, "sqlstate", None) == "55P03" or (
        origin is not None and "LockNotAvailableError" in type(origin).__name__)


async def _land_stat(s, endpoint_id: str, d: dict, *, postgres: bool,
                     lock_timeout_ms: int = _STATS_LOCK_TIMEOUT_MS) -> None:
    """One endpoint's delta as one atomic `col = col + n`; a missing row is inserted and the racing
    loser retries as an update. The caller commits."""
    from sqlalchemy import case, literal, or_, text
    from sqlalchemy import update as sa_update
    from sqlalchemy.exc import IntegrityError

    from .models import ArchiveEndpointStat as Stat

    if postgres:
        # At least 1 ms: PostgreSQL reads 0 as no timeout at all.
        await s.execute(text(f"SET LOCAL lock_timeout = '{max(1, lock_timeout_ms)}ms'"))
    # A delta kept back by a busy row can land after a newer one: it still adds its counts, but
    # the newest fetch and the provider and policy seen with it only move forward.
    fetched = literal(d["newest_fetch"], type_=Stat.newest_fetch.type)
    newer = or_(Stat.newest_fetch.is_(None), Stat.newest_fetch <= fetched)
    values = {"provider": case((newer, literal(d["provider"], type_=Stat.provider.type)),
                               else_=Stat.provider),
              "policy": case((newer, literal(d["policy"], type_=Stat.policy.type)),
                             else_=Stat.policy),
              "newest_fetch": case((newer, fetched), else_=Stat.newest_fetch),
              **{c: getattr(Stat, c) + d[c] for c in _STAT_COUNTS}}
    where = Stat.endpoint_id == endpoint_id
    res = await s.execute(sa_update(Stat).where(where).values(**values))
    if res.rowcount == 0:
        try:
            async with s.begin_nested():
                s.add(Stat(endpoint_id=endpoint_id, provider=d["provider"], policy=d["policy"],
                           newest_fetch=d["newest_fetch"], **{c: d[c] for c in _STAT_COUNTS}))
        except IntegrityError:  # a concurrent flush inserted the row first
            await s.execute(sa_update(Stat).where(where).values(**values))


async def _land_and_commit(s, endpoint_id: str, d: dict, *, postgres: bool,
                           lock_timeout_ms: int) -> bool:
    """True once the endpoint's transaction committed, False when its row stayed locked past the
    lock timeout (rolled back); any other failure rolls back and raises."""
    try:
        from .infra.db import commit_loss_tolerant

        await _land_stat(s, endpoint_id, d, postgres=postgres, lock_timeout_ms=lock_timeout_ms)
        await commit_loss_tolerant(s)
    except Exception as exc:
        await s.rollback()
        if not _is_lock_timeout(exc):
            raise
        return False
    return True


async def _settle_cancelled_step(s, step: asyncio.Future) -> bool | None:
    """After the flush is cancelled: whether the endpoint transaction in flight committed (True),
    did not (False), or did not finish within `_STATS_CANCEL_WAIT_S` (None; it is then cancelled
    and its connection invalidated, so nothing waits on the database). Further cancellations are
    absorbed until then; the caller re-raises."""
    loop = asyncio.get_running_loop()
    end = loop.time() + _STATS_CANCEL_WAIT_S
    while not step.done() and (left := end - loop.time()) > 0:
        try:
            await asyncio.wait({step}, timeout=left)
        except asyncio.CancelledError:
            continue
    if step.done():
        return not step.cancelled() and step.exception() is None and bool(step.result())
    step.cancel()
    for cleanup in (asyncio.wait({step}, timeout=_STATS_CANCEL_WAIT_S),
                    asyncio.wait_for(s.invalidate(), _STATS_CANCEL_WAIT_S)):
        try:
            await cleanup
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - best effort, already abandoned
            pass
    return None


async def flush_stats(*, deadline: float | None = None) -> None:
    """Land every pending delta, one short transaction per endpoint, in endpoint order so two
    processes flushing the same endpoints cannot deadlock. No transaction holds one endpoint's row
    while it waits for another's. An endpoint whose row stays locked past the lock timeout keeps
    its delta for the next flush and the flush moves on; any other failure puts back every delta
    that has not landed and raises.

    With `deadline` (the event loop's clock, drain()'s budget) the wait for a write slot, each
    endpoint's lock wait and the start of each endpoint all fit inside it; endpoints not started
    by then keep their deltas. An endpoint already started is still waited for."""
    from .infra.db import background_session_maker

    global _stat_deltas
    if not _stat_deltas:
        return
    loop = asyncio.get_running_loop()
    taken, _stat_deltas = _stat_deltas, {}
    unlanded = dict(taken)
    busy = 0
    sem = _get_sem()
    try:
        # The archive's write semaphore: the flush is one of its budgeted background sessions.
        if deadline is None:
            await sem.acquire()
        else:
            try:
                await asyncio.wait_for(sem.acquire(), max(0.0, deadline - loop.time()))
            except TimeoutError:
                _restore_deltas(unlanded)
                return
    except BaseException:
        _restore_deltas(unlanded)
        raise
    try:
        async with background_session_maker() as s:
            postgres = s.get_bind().dialect.name == "postgresql"
            for endpoint_id in sorted(taken):
                lock_timeout_ms = _STATS_LOCK_TIMEOUT_MS
                if deadline is not None:
                    remaining_ms = int((deadline - loop.time()) * 1000)
                    if remaining_ms <= 0:
                        break
                    lock_timeout_ms = min(lock_timeout_ms, remaining_ms)
                # Shielded: a cancellation (drain, shutdown) waits for this endpoint's transaction
                # to finish, so whether it committed is known and its delta is put back only if not.
                step = asyncio.ensure_future(_land_and_commit(
                    s, endpoint_id, taken[endpoint_id], postgres=postgres,
                    lock_timeout_ms=lock_timeout_ms))
                try:
                    landed = await asyncio.shield(step)
                except asyncio.CancelledError:
                    committed = await _settle_cancelled_step(s, step)
                    if committed is None:
                        # Unknown outcome: count it at most once rather than maybe twice.
                        _log.warning("archive running totals: an endpoint transaction did not "
                                     "finish within %ss of cancellation; its delta is dropped",
                                     _STATS_CANCEL_WAIT_S)
                    if committed is not False:
                        del unlanded[endpoint_id]
                    raise
                if landed:
                    del unlanded[endpoint_id]
                else:
                    busy += 1
    except BaseException:
        _restore_deltas(unlanded)
        _log.warning("archive running totals flush failed; kept for the next one", exc_info=True)
        raise
    finally:
        sem.release()
    _restore_deltas(unlanded)
    if busy:
        _log.warning("archive running totals: %d endpoint row(s) busy past the lock timeout; "
                     "kept for the next flush", busy)


async def _store(
    *,
    method: str,
    endpoint_id: str,
    provider: str,
    url: str,
    caller_body: bytes,
    headers: dict[str, str],
    status_code: int,
    media_type: str,
    body: bytes,
    origin: str = "caller",
    key_hash: str | None = None,
    body_hash: str | None = None,
    observation: archive_bodies.StorageReport | None = None,
    plan: archive_bodies.WritePlan | None = None,
    origin_org_id: int | None = None,
    scope: str = "",
    reported_headers: dict | None = None,
) -> None:
    """One recording: upsert the key, append a version, keep the change statistics honest.

    The license decides what is KEPT, not what is COUNTED: statistics and the content hash are
    recorded for every metered 2xx (a hash is an identity, not the content), while the body bytes
    are stored only when the catalog entry's cache policy allows it AND the body fits the size
    cap. Oversized bodies are skipped whole, never truncated. Consecutive identical answers
    deduplicate: the new version row points at the row carrying the bytes (`body_of`) — and when
    an identical answer arrives at a key whose bytes were never kept (policy or cap changed), the
    bytes are stored now, so a policy upgrade heals the store forward without a backfill."""
    from sqlalchemy.exc import IntegrityError, NoResultFound

    observation = observation or archive_bodies.StorageReport()
    stored, reason = None, "record_failed"
    kh, landed = key_hash, False
    try:
        kh = key_hash or cache_key(method, endpoint_id, url, caller_body, headers, scope=scope)
        ch = body_hash or content_hash(body)
        plan = plan or _write_plan(endpoint_id, body, origin)
        if plan.storage in ("both", "r2"):
            if origin == "async_terminal":
                try:
                    async with asyncio.timeout(_TERMINAL_UPLOAD_S):
                        plan = await archive_bodies.prepare(body, ch, mode=plan.storage,
                                                           observation=observation, terminal=True)
                except TimeoutError:
                    observation.props["archive_body_upload_status"] = "failed"
                    plan = archive_bodies.WritePlan("db", reason="timeout")
                    _log.error("terminal archive upload deadline exceeded; saving DB evidence")
                if plan.storage is None:
                    plan = archive_bodies.WritePlan("db", reason=plan.reason)
            else:
                plan = await archive_bodies.prepare(body, ch, mode=plan.storage, observation=observation)

        from .domain.catalog import store as catalog_store
        cache = (catalog_store.load().by_id.get(endpoint_id) or {}).get("cache")
        ignore_paths = cache.get("ignore_paths", []) if isinstance(cache, dict) else []
        ignored_matches = set()
        initial_results = {}
        if plan.storage is not None and origin in ("caller", "refresh"):
            async with observation.wait(_get_sem(), "compare_sem_wait"):
                with observation.measure("compare"):
                    ignored_matches = await _ignored_matches(kh, body, ignore_paths, initial_results)

        # Same-key waiters must queue before taking a scarce database-write slot. Otherwise four
        # duplicate recordings can occupy the whole semaphore while only one touches the database.
        async with (
            asyncio.timeout(_TERMINAL_DB_S if origin == "async_terminal" else _STORE_TIMEOUT_S),
            observation.wait(_get_key_lock(kh), "record_key_wait"),
        ):
            async with observation.wait(_get_sem(), "record_sem_wait"):
                # Wall time includes pool checkout, packing, SQL/commit and integrity retries.
                with observation.measure("record_db"):
                    # Postgres row locking handles other processes. A retry also covers the narrow
                    # first-key race, multi-process SQLite, where SELECT FOR UPDATE is ignored, and
                    # a key row retention deleted between the unlocked read and the lock.
                    for attempt in range(4):
                        try:
                            change = await _store_locked(
                                method=method, endpoint_id=endpoint_id, provider=provider, url=url,
                                caller_body=caller_body, headers=headers, status_code=status_code,
                                media_type=media_type, body=body, origin=origin,
                                key_hash=kh, body_hash=ch, plan=plan, ignored_matches=ignored_matches,
                                initial_results=initial_results, origin_org_id=origin_org_id, scope=scope,
                                reported_headers=reported_headers)
                            stored, reason, landed = plan.storage, plan.reason, True
                            break
                        except (IntegrityError, NoResultFound):
                            if attempt == 3:
                                raise
                            await asyncio.sleep(0.01 * (attempt + 1))
        if change is not None and get_settings().archive_change_observation_enabled:
            previous_id, masked_by_ignore = change
            async with observation.wait(_get_sem(), "observe_sem_wait"):
                with observation.measure("observe"):
                    await _observe_change(previous_id, body, endpoint_id, provider, masked_by_ignore)
    except asyncio.CancelledError:
        reason = "cancelled"
        raise
    except TimeoutError:
        reason = "record_timeout"
        _log.error("archive record_timeout for %s", endpoint_id)
    except Exception:  # noqa: BLE001 - a lookup fault must degrade to a live call, never a 500
        reason = "record_failed"
        _log.error("archive recording dropped for %s", endpoint_id, exc_info=True)
    finally:
        observation.finish(storage=stored, reason=reason)
    if not landed and reason != "cancelled" and kh and origin == "caller":
        # A caller's answer that never landed still asked the question now: row retention must
        # not judge the key dormant from timestamps this recording failed to move.
        _touch(kh, force=True)


def _change_json(body: bytes):
    def invalid_constant(_value):
        raise ValueError("non-JSON numeric constant")
    return json.loads(body, parse_constant=invalid_constant)


def _normalized_hash(body: bytes, paths: list[str]) -> str | None:
    """Canonical JSON equality with optional field exclusions; keep raw identity unchanged.

    Ambiguous objects and numbers that Python would round fall back to exact bytes.
    """
    from decimal import Decimal

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def exact_float(text):
        value = float(text)
        if Decimal(str(value)) != Decimal(text):
            raise ValueError("lossy JSON number")
        return value

    def invalid_constant(_value):
        raise ValueError("non-JSON numeric constant")

    try:
        value = json.loads(body, object_pairs_hook=unique_object, parse_float=exact_float,
                           parse_constant=invalid_constant)

        def remove(node, parts):
            part, *rest = parts
            if part == "[*]":
                if isinstance(node, list):
                    if rest:
                        for child in node:
                            remove(child, rest)
                    else:
                        node.clear()
            elif isinstance(node, dict) and part in node:
                if rest:
                    remove(node[part], rest)
                else:
                    del node[part]

        for path in paths:
            # The catalog validates the grammar; keeping [*] as a token also supports root arrays.
            parts = path.replace("[*]", ".[*]").lstrip(".").split(".")
            remove(value, parts)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                               allow_nan=False).encode()
        return content_hash(canonical)
    except (ValueError, UnicodeError, RecursionError):
        return None


async def _change_compute(fn, *args):
    """Keep the caller's semaphore slot until its CPU job really finishes on cancellation."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def _has_change_body(snapshot) -> bool:
    # Legacy rows may have a deferred body and no location marker: preserve their fallback.
    # R2 may hold backfilled bytes even after the legacy DB copy/location was pruned.
    return (archive_bodies._r2_first("observation")
            or snapshot.body_storage in ("both", "r2")
            or snapshot.body_of is not None
            or snapshot.__dict__.get("body", True) is not None)


async def _ignored_matches(key_hash: str, body: bytes, paths: list[str],
                           initial_results: dict | None = None) -> set[int]:
    """Pre-read at most latest/decisive bodies; the writer accepts only its actual baseline ID.

    A concurrent writer can invalidate this sample. That observation falls back to raw hashes,
    without keeping a DB connection/row lock across object I/O or adding a second write.
    """
    from sqlalchemy import select
    from .infra.db import background_session_maker
    from .models import ArchiveKey, ArchiveSnapshot
    from .domain.catalog.results import classify, has_result_rules

    matches = set()
    try:
        async with asyncio.timeout(_CHANGE_TIMEOUT_S):
            async with background_session_maker() as s:
                key = (await s.execute(select(ArchiveKey).where(
                    ArchiveKey.key_hash == key_hash))).scalar_one_or_none()
                if key is None:
                    return matches
                latest = (await s.execute(select(ArchiveSnapshot.id).where(
                    ArchiveSnapshot.key_id == key.id).order_by(ArchiveSnapshot.version.desc())
                    .limit(1))).scalar_one_or_none()
                ids = {i for i in (latest, key.result_snapshot_id) if i is not None}
                rows = (await s.execute(select(ArchiveSnapshot).where(
                    ArchiveSnapshot.key_id == key.id, ArchiveSnapshot.id.in_(ids))
                    .options(*archive_bodies.read_options("observation")))).scalars().all()
                raw_hash = content_hash(body)
                matches.update(row.id for row in rows if row.content_hash == raw_hash)
                initialize = (latest if initial_results is not None
                              and archive_bodies._r2_first("initialization") and has_result_rules(key.endpoint_id)
                              and (key.result_state is None or any(
                                  row.id == latest and row.version != key.result_observed_version for row in rows))
                              else None)
                for row in rows:
                    if row.id == initialize and row.content_hash == raw_hash:
                        initial_results[row.id] = classify(key.endpoint_id, row.status_code, body)
                pointers = [(row, await archive_bodies.pointer(s, row, "observation"))
                            for row in rows if row.content_hash != raw_hash and _has_change_body(row)]
            if not pointers:
                return matches
            # New keys and raw-identical baselines need no JSON parsing or serialization.
            # Close the pointer session before any off-thread work or object I/O.
            new_hash = await _change_compute(_normalized_hash, body, paths)
            for row, pointer in pointers:
                if new_hash is None and row.id != initialize:
                    continue
                previous = await archive_bodies.read(
                    pointer, "initialization" if row.id == initialize else "observation")
                if previous is None:
                    change_outcomes["ignore_body_unavailable"] += 1
                else:
                    if row.id == initialize:
                        initial_results[row.id] = classify(key.endpoint_id, row.status_code, previous)
                    if new_hash is not None and await _change_compute(_normalized_hash, previous, paths) == new_hash:
                        matches.add(row.id)
    except Exception:  # noqa: BLE001
        change_outcomes["ignore_comparison_failed"] += 1
    return matches


def _change_summary(old_body: bytes, new_body: bytes) -> dict:
    """Report structure only; array indices collapse, containers stop at depth six."""
    try:
        old, new = _change_json(old_body), _change_json(new_body)
    except (ValueError, UnicodeError, RecursionError):
        return dict(changed_paths=["non_json"], path_count=1, truncated=False,
                    leaf_count=0, sole_path="non_json", masked_by_ignore=False)

    paths: set[str] = set()
    missing = object()

    def equal(left, right):
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            return left.keys() == right.keys() and all(equal(v, right[k]) for k, v in left.items())
        if isinstance(left, list):
            return len(left) == len(right) and all(equal(a, b) for a, b in zip(left, right))
        return left == right

    def walk(left, right, path, depth):
        if depth >= 6:
            if not equal(left, right):
                paths.add(path or "$")
        elif isinstance(left, dict) and isinstance(right, dict):
            for key in left.keys() | right.keys():
                walk(left.get(key, missing), right.get(key, missing),
                     f"{path}.{key}" if path else key, depth + 1)
        elif isinstance(left, list) and isinstance(right, list):
            for i in range(max(len(left), len(right))):
                walk(left[i] if i < len(left) else missing,
                     right[i] if i < len(right) else missing, path + "[*]", depth + 1)
        elif not equal(left, right):
            paths.add(path or "$")

    def leaves(value, depth=0):
        if depth >= 6 or not isinstance(value, (dict, list)) or not value:
            return 1
        return sum(leaves(v, depth + 1) for v in
                   (value.values() if isinstance(value, dict) else value))

    walk(old, new, "", 0)
    ordered = sorted(paths)
    return dict(changed_paths=ordered[:20], path_count=len(paths), truncated=len(paths) > 20,
                leaf_count=leaves(new), sole_path=ordered[0] if len(paths) == 1 else None,
                masked_by_ignore=False)


async def _read_change_body(snapshot_id: int) -> bytes | None:
    from sqlalchemy import select
    from .infra.db import background_session_maker
    from .models import ArchiveSnapshot

    async with background_session_maker() as s:
        row = (await s.execute(select(ArchiveSnapshot).where(ArchiveSnapshot.id == snapshot_id)
                              .options(*archive_bodies.read_options("observation")))).scalar_one_or_none()
        pointer = (await archive_bodies.pointer(s, row, "observation")
                   if row is not None and _has_change_body(row) else None)
    return await archive_bodies.read(pointer, "observation") if pointer is not None else None


async def _observe_change(previous_id: int, body: bytes, endpoint_id: str, provider: str,
                          masked_by_ignore: bool = False) -> None:
    from . import analytics

    try:
        async with asyncio.timeout(_CHANGE_TIMEOUT_S):
            previous = await _read_change_body(previous_id)
            if previous is None:
                change_outcomes["body_unavailable"] += 1
                return
            props = await _change_compute(_change_summary, previous, body)
            props["masked_by_ignore"] = masked_by_ignore
            analytics.capture("archive", "archive_change_observed",
                              dict(endpoint_id=endpoint_id, provider=provider, **props))
            change_outcomes["observed"] += 1
    except Exception:  # noqa: BLE001 - one dead key must not stop the pass
        # Observation is optional and happens after commit. Never log provider bytes/errors.
        change_outcomes["observation_failed"] += 1


async def _lock_archive_key(s, key_id: int):
    """Lock and refresh a key whose earlier unlocked lookup may be stale in the identity map."""
    from sqlalchemy import select

    from .models import ArchiveKey

    return (await s.execute(
        select(ArchiveKey).where(ArchiveKey.id == key_id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().one()


async def _snapshot_body(session, snapshot):
    from .models import ArchiveSnapshot

    body = _unpack(snapshot.body, snapshot.enc)
    if body is None and snapshot.body_of is not None:
        carrier = await session.get(ArchiveSnapshot, snapshot.body_of)
        if carrier is not None and carrier.key_id == snapshot.key_id:
            body = _unpack(carrier.body, carrier.enc)
    return body


async def _store_locked(
    *,
    method: str,
    endpoint_id: str,
    provider: str,
    url: str,
    caller_body: bytes,
    headers: dict[str, str],
    status_code: int,
    media_type: str,
    body: bytes,
    origin: str = "caller",
    key_hash: str | None = None,
    body_hash: str | None = None,
    plan: archive_bodies.WritePlan,
    ignored_matches: set[int] | None = None,
    initial_results: dict | None = None,
    origin_org_id: int | None = None,
    scope: str = "",
    reported_headers: dict | None = None,
) -> tuple[int, bool] | None:
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from .domain.catalog import store as catalog_store
    from .domain.catalog.results import classify, has_result_rules
    from .infra.db import background_session_maker, commit_loss_tolerant
    from .models import ArchiveKey, ArchiveSnapshot

    # Only a caller's answer is a cache entry a later call can make again. A task's terminal answer
    # is the copy `GET /calls/{id}/result` serves after the poll, and a refresh snapshot is what
    # `refresh_once` counts against treg's daily paid-refresh cap.
    commit = commit_loss_tolerant if origin == "caller" else (lambda s: s.commit())
    result_aware = has_result_rules(endpoint_id)
    result = classify(endpoint_id, status_code, body) if result_aware else None
    entry = catalog_store.load().by_id.get(endpoint_id)
    pol = policy(entry)
    # `record()` hands both hashes in, computed once on the call path; the fallback keeps
    # `_store` callable on its own (tests).
    kh = key_hash or cache_key(method, endpoint_id, url, caller_body, headers, scope=scope)
    ch = body_hash or content_hash(body)
    now = _utcnow()

    async with background_session_maker() as s:
        key = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == kh))).scalars().one_or_none()
        if key is None:
            # The request shape is stored WITH the key so the refresh worker can re-ask the
            # exact question later. It is the pre-injection request: credentials cannot be in
            # it (they are added inside the relay, after this shape is fixed).
            kept = {k.lower(): v.strip() for k, v in (headers or {}).items()
                    if k.lower() in ("accept", "accept-language") and v.strip()}
            key = ArchiveKey(key_hash=kh, endpoint_id=endpoint_id, provider=provider,
                             policy=pol, fetched_at=now,
                             last_requested_at=now if origin == "caller" else None,
                             ttl_s=ttl_for(entry),
                             req_method=method.upper(), req_url=url,
                             req_body=_request_body_to_keep(caller_body), req_headers=kept,
                             # "org" | "conn" for a private key; NULL = public (and every
                             # key from before the column). The refresh worker skips private
                             # keys: treg's platform key cannot re-ask a private question.
                             scope=scope.split(":", 1)[0] if scope else None)
            s.add(key)
            try:
                await commit(s)
            except IntegrityError:  # two first-calls raced; the winner's row is the key
                await s.rollback()
                key = (await s.execute(
                    select(ArchiveKey).where(ArchiveKey.key_hash == kh))).scalars().one()

        # Snapshot versions are allocated from the newest row. Serialize that read and insert per
        # key across processes; the in-process semaphore only bounds pool pressure and cannot stop
        # two processes from both choosing version N+1. Re-lock after the key-creation commit
        # as well, because that commit necessarily released the insert transaction's locks.
        key = await _lock_archive_key(s, key.id)

        newest_row = (await s.execute(
            select(ArchiveSnapshot, ArchiveSnapshot.body.is_not(None))
            .options(*archive_bodies.read_options("initialization"))
            .where(ArchiveSnapshot.key_id == key.id)
            .order_by(ArchiveSnapshot.version.desc()).limit(1))).first()
        newest, newest_has_body = newest_row if newest_row else (None, False)
        new_key = newest is None            # first version ⇒ this recording created the key
        seen_before = (key.stable_seen, key.change_seen)

        if plan.storage in ("r2", "both") and await _object_may_be_gone(s, ch):
            plan = archive_bodies.WritePlan("db", reason="object_delete_pending")
        stored, enc = _pack(body) if plan.keep_db else (None, None)
        snap = ArchiveSnapshot(
            key_id=key.id, version=1 if newest is None else newest.version + 1,
            status_code=status_code, media_type=media_type, content_hash=ch,
            body=stored, enc=enc, size_bytes=len(body),
            fetched_at=now, origin=origin, body_storage=plan.storage,
            origin_org_id=origin_org_id, reported_headers=reported_headers)
        # Byte deduplication is independent of usefulness, including empty history.
        if newest is not None and newest.content_hash == ch:
            carrier = newest.body_of or (newest.id if newest_has_body else None)
            if plan.keep_db and carrier is not None:
                snap.body, snap.body_of = None, carrier

        baseline = None
        if not result_aware:
            baseline = newest
            key.result_state = key.result_snapshot_id = None
        elif (key.result_state is None or
                (newest is not None and key.result_observed_version != newest.version)):
            # Upgrade lazily from the latest version only. Never search past an empty result.
            key.result_state = "unknown"
            key.result_snapshot_id = None
            if newest is not None:
                # Accept pre-read evidence only for the actual locked baseline. A deadline or
                # race must not discard an existing DB baseline; retain the original DB-only
                # initialization as a last fallback. Object I/O must never enter this lock.
                previous = (initial_results or {}).get(newest.id)
                if previous is None:
                    if "body" not in newest.__dict__:
                        await s.refresh(newest, ["body"])
                    previous_body = await _snapshot_body(s, newest)
                    if archive_bodies._r2_first("initialization"):
                        change_outcomes["initialization_db_recovered" if previous_body is not None
                                        else "initialization_db_unavailable"] += 1
                    if previous_body is not None:
                        previous = classify(endpoint_id, newest.status_code, previous_body)
                if previous is not None and previous.state in ("found", "empty"):
                    key.result_state = previous.state
                    key.result_snapshot_id = newest.id
                    baseline = newest
        elif key.result_snapshot_id is not None:
            baseline = await s.get(ArchiveSnapshot, key.result_snapshot_id,
                                   options=archive_bodies.read_options("initialization"))
            if baseline is not None and baseline.key_id != key.id:
                baseline = None

        previous_state = key.result_state if result_aware else "found"
        next_state = result.state if result_aware else "found"
        masked_by_ignore = False
        comparison_baseline = None
        decisive = next_state in ("found", "empty") and origin != "async_terminal"
        if decisive and baseline is not None and (previous_state, next_state) != ("empty", "empty"):
            stable = previous_state == next_state == "found" and (
                baseline.content_hash == ch or baseline.id in (ignored_matches or ()))
            masked_by_ignore = stable and baseline.content_hash != ch
            if stable:
                key.stable_seen += 1
            else:
                key.change_seen += 1
                key.last_changed_at = now
            learn(key, stable=stable, entry=entry)
            # Both event properties must describe the pair that drove TTL learning. The
            # newest row may only be intervening unknown/error evidence, not this baseline.
            comparison_baseline = baseline
        key.fetched_at, key.policy = now, pol
        if origin == "caller":     # a refresh is treg asking itself — never demand
            key.last_requested_at = now
        s.add(key)
        s.add(snap)
        # Make version conflicts explicit here, before any stats query or commit handling. The
        # IntegrityError leaves this function and the outer loop retries the whole transaction.
        await s.flush()
        key.result_observed_version = snap.version if result_aware else None
        if decisive and result_aware:
            key.result_state = result.state
            key.result_snapshot_id = snap.id
            s.add(key)
        stable_d, changed_d = key.stable_seen - seen_before[0], key.change_seen - seen_before[1]
        await _ensure_stat_row(s, endpoint_id=endpoint_id, provider=provider, pol=pol)
        if scope and plan.storage in ("r2", "both"):
            # A private body already uploaded: erasure finds the object only through this row.
            await s.commit()
        else:
            await commit(s)
        _stat_rows.add(endpoint_id)
        _count_stats(endpoint_id=endpoint_id, provider=provider, pol=pol, new_key=new_key,
                     stable_d=stable_d, changed_d=changed_d, kept=plan.storage is not None,
                     size=len(body), now=now)
        return ((comparison_baseline.id, masked_by_ignore)
                if comparison_baseline is not None and comparison_baseline.content_hash != ch
                and plan.storage is not None and _has_change_body(comparison_baseline)
                and get_settings().archive_change_observation_enabled
                and origin in ("caller", "refresh") else None)


# The pruner — profit-shaped shelf clearing. A served hit is revenue with no vendor cost, so a
# body's right to disk is its earning potential. It strips BYTES only: every version row stays
# (hash, size, timestamp — the history and the statistics are untouched), the newest version of
# every key stays whole (serving and change-detection need it), and a dedup carrier is never
# stripped while a kept version still points at it.
#
# Rank of removal, first to go:
#   1. Old versions of keys the learner marked never-servable (TTL_NEVER) — they can never sell.
#   2. Old versions beyond the newest `archive_prune_keep_versions` on keys nobody has demanded
#      recently, oldest first, once they pass `archive_prune_min_age_days`.
# Archive-policy endpoints are exempt: their history is the future data product.

_PRUNE_DEMAND_GRACE_DAYS = 14  # a key demanded in this window keeps its full version budget


def prune_enabled() -> bool:
    return recording() and get_settings().archive_prune_batch > 0


async def prune_worker() -> None:
    """Run forever from lifespan; same discipline as refresh_worker."""
    while True:
        try:
            done = await prune_once()
            if done:
                _log.info("archive prune: %d body(ies) stripped", done)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _log.warning("archive prune pass failed", exc_info=True)
        await asyncio.sleep(get_settings().archive_prune_interval_s)


async def prune_once() -> int:
    """One bounded pass. Returns how many bodies were stripped."""
    if not prune_enabled():
        return 0
    from sqlalchemy import select, update as sa_update

    from .infra.db import background_session_maker
    from .models import ArchiveEndpointStat, ArchiveKey, ArchiveSnapshot

    s_cfg = get_settings()
    batch = s_cfg.archive_prune_batch
    keep_n = max(1, s_cfg.archive_prune_keep_versions)
    min_age = _utcnow() - timedelta(days=s_cfg.archive_prune_min_age_days)
    demand_floor = _utcnow() - timedelta(days=_PRUNE_DEMAND_GRACE_DAYS)
    stripped = 0

    async with background_session_maker() as s:
        # Candidate keys, worst earners first: never-servable, then long-undemanded.
        keys = (await s.execute(
            select(ArchiveKey)
            .where(ArchiveKey.policy != CACHE_ARCHIVE)
            .where((ArchiveKey.ttl_s == TTL_NEVER)
                   | (ArchiveKey.last_requested_at.is_(None))
                   | (ArchiveKey.last_requested_at < demand_floor))
            .order_by((ArchiveKey.ttl_s == TTL_NEVER).desc(), ArchiveKey.last_requested_at)
            .limit(2000))).scalars().all()

        # Answers a live retry row points to instead of holding its own copy (idempotency trim,
        # Alembic 0065/0066): stripping one would turn that row's replay into a 410 for an answer the
        # team paid for, inside its window. Read once per pass, over the partial index.
        from .models import IdempotentCall
        retry_needed = set((await s.execute(
            select(IdempotentCall.archive_content_hash).distinct()
            .where(IdempotentCall.archive_content_hash.is_not(None),
                   IdempotentCall.expires_at > _utcnow()))).scalars().all())

        for key in keys:
            if stripped >= batch:
                break
            versions = (await s.execute(
                select(ArchiveSnapshot).where(ArchiveSnapshot.key_id == key.id)
                .order_by(ArchiveSnapshot.version.desc()))).scalars().all()
            if not versions:
                continue
            budget = 1 if key.ttl_s == TTL_NEVER else keep_n
            # Decide the strip set FIRST, then protect the carriers of everything that survives —
            # a surviving version may reference a body on an older row (dedup), and stripping the
            # carrier would silently orphan it.
            candidates = [v for v in versions[budget:]
                          if v.id != key.result_snapshot_id
                          and v.body is not None
                          and (key.ttl_s == TTL_NEVER or v.fetched_at <= min_age)]
            surviving = [v for v in versions if v not in candidates]
            needed = [v for v in versions if v.content_hash in retry_needed]
            protected = ({v.id for v in surviving} | {v.id for v in needed}
                         | {v.body_of for v in [*surviving, *needed] if v.body_of is not None})
            freed_bytes = 0
            freed_n = 0
            for v in candidates:
                if v.id in protected:
                    continue
                v.body, v.enc = None, None
                if v.body_storage == "both":
                    v.body_storage = "r2"
                else:
                    v.body_storage = None
                    freed_n += 1
                    freed_bytes += v.size_bytes
                s.add(v)
                stripped += 1
                if stripped >= batch:
                    break
            if freed_n:
                await s.execute(sa_update(ArchiveEndpointStat)
                                .where(ArchiveEndpointStat.endpoint_id == key.endpoint_id)
                                .values(bodies_kept=ArchiveEndpointStat.bodies_kept - freed_n,
                                        kept_bytes=ArchiveEndpointStat.kept_bytes - freed_bytes))
        await s.commit()
    return stripped


# Reading one call's stored answer back (the team-facing `/calls/{id}/result`)

def _decode(body: bytes | None) -> str | None:
    if body is None:
        return None
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return None


async def resolve_result(key_hash: str, content_hash: str, *, prefer_bytes: bool = False,
                         verify: bool = False, diagnostics: dict | None = None) -> dict[str, Any] | None:
    """The request shape and the stored answer a call row points at, or None when the key or
    that exact answer is no longer on file.

    `content_hash` names the exact bytes of the provider's answer (dedup means several versions can
    share them — the newest matching version is the one reported). Follows a `body_of` reference
    to the row carrying the bytes; a hash-only version returns `stored=False` with the bytes
    honestly absent. Never raises on decode: a non-UTF-8 body reports `body_text=None`.

    `prefer_bytes` reads, among the versions with that hash (the same bytes, so never another
    answer), one that kept a database copy, else one in object storage, before a newer hash-only
    one. `verify` checks the bytes read against `content_hash` before they are decoded: a copy that
    no longer matches (damaged in place) reports `stored=False`, as an unreadable one does.
    `diagnostics` receives the body read's report (`archive_bodies.read`)."""
    from sqlalchemy import case, select

    from .models import ArchiveKey, ArchiveSnapshot

    from .infra.db import session_maker

    async with session_maker() as session:
        key = (await session.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == key_hash))).scalars().one_or_none()
        if key is None:
            return None
        order = ArchiveSnapshot.version.desc(),
        if prefer_bytes:
            order = (case((ArchiveSnapshot.body.is_not(None), 0), (ArchiveSnapshot.body_of.is_not(None), 1),
                          (ArchiveSnapshot.body_storage.in_(("r2", "both")), 2), else_=3),) + order
        snap = (await session.execute(
            select(ArchiveSnapshot).options(*archive_bodies.read_options("result"))
            .where(ArchiveSnapshot.key_id == key.id, ArchiveSnapshot.content_hash == content_hash)
            .order_by(*order).limit(1))).scalars().first()
        if snap is None:
            return None
        pointer = await archive_bodies.pointer(session, snap, "result")
    body = await archive_bodies.read(pointer, "result", diagnostics=diagnostics)
    request_body, request_body_omitted = stored_request_body(key.req_body)
    if verify and body is not None and hashlib.sha256(body).hexdigest() != content_hash:
        _log.warning("archived answer does not match its hash: snapshot %s", snap.id)
        if diagnostics is not None:
            diagnostics["cache_body_fallback_reason"] = "hash_mismatch"
        body = None
    return {
        "stored": body is not None,
        "request": {"method": key.req_method or "", "url": key.req_url or "",
                    "body_text": _decode(request_body),
                    **({"body_omitted": request_body_omitted} if request_body_omitted else {})},
        "response": {"status_code": snap.status_code, "media_type": snap.media_type,
                     "size_bytes": snap.size_bytes, "fetched_at": snap.fetched_at.isoformat(),
                     "origin": snap.origin, "version": snap.version,
                     "body_text": _decode(body)},
    }


_ON_FILE_CHUNK = 200


async def bytes_on_file(session, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Which `(key_hash, content_hash)` answers still carry their bytes: in object storage, in the
    row, or through a `body_of` carrier. A hash-only version (licence or size refused the bytes) is
    not on file. Metadata only: no body is read. For retry rows dropping their own copy.

    Keys first, then their snapshots by `key_id`; the content hash is compared here, never in SQL.
    A common answer (an empty result) is shared by a large part of `archivesnapshot`, and a
    `content_hash IN` filter lets the planner walk every snapshot of it. Each statement names at
    most `_ON_FILE_CHUNK` keys, so one page's lookup is several short statements under the trim's
    per-statement timeout, not one long one, and keeps only the asked pairs it returned, so a
    key's long history is not carried from one chunk to the next."""
    from sqlalchemy import or_, select

    from .models import ArchiveKey, ArchiveSnapshot

    if not pairs:
        return set()
    key_hashes = sorted({k for k, _ in pairs})
    keys: dict[int, str] = {}
    for start in range(0, len(key_hashes), _ON_FILE_CHUNK):
        keys.update((await session.execute(
            select(ArchiveKey.id, ArchiveKey.key_hash)
            .where(ArchiveKey.key_hash.in_(key_hashes[start:start + _ON_FILE_CHUNK])))).tuples().all())
    key_ids = sorted(keys)
    found: set[tuple[str, str]] = set()
    for start in range(0, len(key_ids), _ON_FILE_CHUNK):
        rows = await session.stream(
            select(ArchiveSnapshot.key_id, ArchiveSnapshot.content_hash)
            .where(ArchiveSnapshot.key_id.in_(key_ids[start:start + _ON_FILE_CHUNK]),
                   or_(ArchiveSnapshot.body_storage.in_(("r2", "both")), ArchiveSnapshot.body.is_not(None),
                       ArchiveSnapshot.body_of.is_not(None)))
            .execution_options(yield_per=1000))
        async for key_id, content in rows:
            if (pair := (keys[key_id], content)) in pairs:
                found.add(pair)
    return found


def answer_on_file(key_hash: str, body_hash: str):
    """A SQL condition: the answer `(key_hash, body_hash)` still carries its bytes (as in
    `bytes_on_file`), for a statement that must re-check it as it writes."""
    from sqlalchemy import exists, or_

    from .models import ArchiveKey, ArchiveSnapshot

    return exists().where(
        ArchiveSnapshot.key_id == ArchiveKey.id, ArchiveKey.key_hash == key_hash,
        ArchiveSnapshot.content_hash == body_hash,
        or_(ArchiveSnapshot.body_storage.in_(("r2", "both")), ArchiveSnapshot.body.is_not(None),
            ArchiveSnapshot.body_of.is_not(None)))


async def lock_keys_for_share(session, key_hashes: set[str]) -> set[str]:
    """Lock the given keys `FOR SHARE SKIP LOCKED` in the caller's transaction -> the hashes
    locked. Row retention deletes a key only under `FOR UPDATE SKIP LOCKED`, so a key held here
    stays until the caller commits; a key retention holds (or has deleted) is not returned."""
    from sqlalchemy import select

    from .models import ArchiveKey

    if not key_hashes:
        return set()
    return set((await session.execute(
        select(ArchiveKey.key_hash).where(ArchiveKey.key_hash.in_(key_hashes))
        .order_by(ArchiveKey.id)
        .with_for_update(read=True, skip_locked=True))).scalars().all())


async def answer_bytes(key_hash: str, body_hash: str) -> bytes | None:
    """The exact bytes of one archived answer, or None when they are gone or do not match the hash.
    No DB connection is held while object storage is read."""
    from sqlalchemy import select

    from .infra.db import session_maker
    from .models import ArchiveKey, ArchiveSnapshot

    async with session_maker() as session:
        snap = (await session.execute(
            select(ArchiveSnapshot).options(*archive_bodies.read_options("result"))
            .join(ArchiveKey, ArchiveKey.id == ArchiveSnapshot.key_id)
            .where(ArchiveKey.key_hash == key_hash, ArchiveSnapshot.content_hash == body_hash)
            .order_by(ArchiveSnapshot.version.desc()).limit(1))).scalars().first()
        if snap is None:
            return None
        pointer = await archive_bodies.pointer(session, snap, "result")
    body = await archive_bodies.read(pointer, "result")
    return body if body is not None and content_hash(body) == body_hash else None


# Serving - the cache answers instead of the vendor. The lookup replaces only the network trip:
# reserve, settle, audit and the cost header all run exactly as on a live call, and the response
# is tagged cached.

# Default freshness: FIXED guesses per capability prefix, longest prefix wins, seconds. These are
# deliberately conservative starting values, not knowledge - the learner replaces them per
# key. A vendor-declared `cache.max_age_s` (CoinGecko's 24h refresh duty) always CAPS the result.
_TTL_DEFAULTS: tuple[tuple[str, int], ...] = (
    ("crypto.price", 300),        # live-ish market numbers: minutes, not hours
    ("crypto.", 3600),
    ("web.search", 3600),         # SERPs move within hours
    ("web.papers", 86400),        # scholarly metadata barely moves
    ("people.", 7 * 86400),       # person/company enrichment: weeks in practice, start at one
    ("company.", 7 * 86400),
    ("seo.", 86400),              # backlink/rank profiles: days
)
DEFAULT_TTL_S = 3600
# A capability SEGMENT that names moving data caps the window HARD — the default, a learned
# timer, and serving alike — because the learner cannot tell "stable over the weekend" from
# "stable": a live quote or a trending list that was flat across refetches must still not be
# served hours later. Exact segments, then segment prefixes (`hot_search`, `trending`, `trends`).
_TTL_VOLATILE_SEGMENTS: dict[str, int] = {
    "live": 60, "lives": 60, "realtime": 60, "quote": 60, "quotes": 60, "price": 300,
}
_TTL_VOLATILE_SEGMENT_PREFIXES: tuple[tuple[str, int], ...] = (("hot", 300), ("trend", 300))


def volatile_max_age_s(entry: dict[str, Any] | None) -> int | None:
    """The hard ceiling for a capability that names moving data, else None."""
    capability = str((entry or {}).get("capability") or "").lower()
    caps = []
    for segment in capability.split("."):
        if segment in _TTL_VOLATILE_SEGMENTS:
            caps.append(_TTL_VOLATILE_SEGMENTS[segment])
        caps.extend(s for prefix, s in _TTL_VOLATILE_SEGMENT_PREFIXES if segment.startswith(prefix))
    return min(caps) if caps else None


def declared_max_age_s(entry: dict[str, Any] | None) -> int | None:
    """Vendor ceiling only; static capability defaults must not cap learned TTLs."""
    declared = (entry or {}).get("cache")
    if not isinstance(declared, dict):
        return None
    try:
        cap = int(declared.get("max_age_s") or 0)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


def ttl_for(entry: dict[str, Any] | None) -> int:
    """The phase-1 freshness window for one endpoint, in seconds. Longest matching capability
    prefix from the fixed table (else the 1-hour default), always capped by the vendor's own
    declared ceiling when the judged `cache` block carries `max_age_s`."""
    capability = str((entry or {}).get("capability") or "")
    ttl = DEFAULT_TTL_S
    best = -1
    for prefix, seconds in _TTL_DEFAULTS:
        if capability.startswith(prefix) and len(prefix) > best:
            best, ttl = len(prefix), seconds
    for ceiling in (declared_max_age_s(entry), volatile_max_age_s(entry)):
        if ceiling is not None:
            ttl = min(ttl, ceiling)
    return ttl


def caller_forces_live(headers) -> bool:
    """`Cache-Control: no-cache` (or no-store) is the caller's veto — always honored, billed as
    the live call it causes. This is also the read-after-write escape: the archive never guesses
    cross-endpoint effects (that would be modeling the upstream)."""
    cc = (headers.get("cache-control") or "").lower()
    return "no-cache" in cc or "no-store" in cc


def caller_max_age_s(headers) -> int | None:
    """`X-Treg-Max-Age`: the caller's own freshness bar in seconds, tightening (never widening)
    the endpoint's window. Malformed values are ignored — a typo must not change behavior."""
    raw = headers.get("x-treg-max-age")
    if raw is None:
        return None
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


async def lookup(
    *,
    method: str,
    endpoint_id: str,
    url: str,
    caller_body: bytes,
    request_headers,
    cohort: str = "",
    diagnostics: dict | None = None,
    org_id: int | None = None,
    price_repeat: bool = False,
    scopes: list[str] | None = None,
) -> dict[str, Any] | None:
    """A fresh stored answer for this exact question, or None (= make the live call).

    None on every uncertain branch: serving off, caller veto, unjudged/forbidden policy, no
    snapshot, stale snapshot, bytes not on file. `scopes` (see `scope_tags`, default public
    only) are the cache-key scopes this caller may read, tried in order; a private scope can
    only ever hold answers its own org or connection fetched. The age check runs against the
    newest snapshot's own fetch time, and the window is min(endpoint TTL, caller X-Treg-Max-Age).
    Returns the verbatim stored bytes plus what the hook needs for headers: fetched_at and age_s
    - and, when `price_repeat` (a metered caller), `repeat_for_org`: whether `org_id` has already
    paid for this question, which the settle turns into the repeat price."""
    def miss(reason: str):
        if diagnostics is not None:
            diagnostics["cache_outcome"] = reason
        return None

    try:
        if not serving():
            return miss("mode_disabled")
        if caller_forces_live(request_headers):
            return miss("caller_bypass")
        from .domain.catalog import store as catalog_store
        from .domain.catalog.results import has_result_rules

        entry = catalog_store.load().by_id.get(endpoint_id)
        selection = rollout_reason(endpoint_id, cohort, str((entry or {}).get("capability") or ""))
        if selection != "selected":
            return miss(selection)
        result_aware = has_result_rules(endpoint_id)
        if not storable(entry):
            return miss("policy_excluded")
        wanted = caller_max_age_s(request_headers)
        keyed_headers = {k: request_headers.get(k, "") for k in ("accept", "accept-language")}
        outcome = None
        for scope in (scopes or [""]):
            kh = cache_key(method, endpoint_id, url, caller_body, keyed_headers, scope=scope)
            outcome = await _lookup_key(
                kh, entry=entry, endpoint_id=endpoint_id, result_aware=result_aware,
                wanted=wanted, org_id=org_id, price_repeat=price_repeat, diagnostics=diagnostics)
            if isinstance(outcome, dict):
                if diagnostics is not None:
                    diagnostics["cache_outcome"] = "hit"
                    diagnostics["cache_scope"] = scope.split(":", 1)[0] if scope else "public"
                _touch(kh)
                return outcome
        return miss(outcome or "key_missing")
    except Exception:  # noqa: BLE001 — a lookup fault must degrade to a live call, never a 500
        _log.warning("archive lookup failed for %s - serving live", endpoint_id, exc_info=True)
        return miss("lookup_error")


async def _lookup_key(kh: str, *, entry, endpoint_id: str, result_aware: bool,
                      wanted: int | None, org_id: int | None, price_repeat: bool,
                      diagnostics: dict | None) -> dict[str, Any] | str:
    """One scope's attempt: the served answer, or the miss reason."""
    from sqlalchemy import select

    from .domain.catalog.results import classify, fails_expect
    # The API pool, deliberately: a lookup runs INSIDE a caller's /call/. Every other session in
    # this module is a write nobody awaits and goes to the background pool; this one is on the
    # hot path and must not queue behind them.
    from .infra.db import session_maker
    from .models import ArchiveKey, ArchiveKeyOrg, ArchiveSnapshot

    def miss(reason: str) -> str:
        return reason

    async with session_maker() as s:
        key = (await s.execute(
            select(ArchiveKey).where(ArchiveKey.key_hash == kh))).scalars().one_or_none()
        if key is None:
            return miss("key_missing")
        if key.ttl_s == TTL_NEVER:
            return miss("ttl_disabled")
        window = key.ttl_s if key.ttl_s > 0 else ttl_for(entry)
        for ceiling in (declared_max_age_s(entry), volatile_max_age_s(entry),
                        get_settings().archive_serve_max_age_s.get(endpoint_id), wanted):
            if ceiling is not None:
                window = min(window, ceiling)
        if window <= 0:
            return miss("ttl_disabled")
        newest = (await s.execute(
            select(ArchiveSnapshot).options(*archive_bodies.read_options("lookup")).where(ArchiveSnapshot.key_id == key.id)
            .order_by(ArchiveSnapshot.version.desc()).limit(1))).scalars().first()
        # Older writers can still append during a rolling deploy. A version they wrote
        # invalidates our saved decision; classify that newest body as legacy evidence.
        assessed = (result_aware and newest is not None and key.result_state is not None
                    and key.result_observed_version == newest.version)
        if assessed:
            if key.result_state != "found":
                return miss("result_" + key.result_state)
            newest = await s.get(ArchiveSnapshot, key.result_snapshot_id, options=archive_bodies.read_options("lookup"))
            if newest is not None and newest.key_id != key.id:
                return miss("snapshot_unavailable")
        if newest is None or not (200 <= newest.status_code < 300):
            return miss("snapshot_unavailable")
        age_s = int((_utcnow() - newest.fetched_at).total_seconds())
        if diagnostics is not None:
            diagnostics.update(cache_age_s=age_s, cache_window_s=window)
        if age_s < 0 or age_s > window:
            return miss("stale")
        pointer = await archive_bodies.pointer(s, newest, "lookup")
        reported_headers = newest.reported_headers
        repeat = False
        if price_repeat and org_id is not None:
            repeat = (await s.execute(
                select(ArchiveKeyOrg.key_hash).where(ArchiveKeyOrg.org_id == org_id,
                                                     ArchiveKeyOrg.key_hash == kh)
                .limit(1))).first() is not None
    body = await archive_bodies.read(pointer, "lookup", diagnostics=diagnostics)
    if body is None:
        return miss("body_missing")
    if result_aware:
        result = classify(endpoint_id, newest.status_code, body)
        if result.state != "found":
            return miss("result_" + result.state)
    elif fails_expect(endpoint_id, body) is not None:
        # Recorded before the recorder learned the endpoint's `expect` rule: the provider said the
        # request failed, so it is not an answer to serve.
        return miss("result_error")
    return {"body": body, "media_type": newest.media_type,
            "status_code": newest.status_code, "fetched_at": newest.fetched_at,
            "age_s": age_s, "repeat_for_org": repeat,
            # What settlement reads off the answer's headers (None: nothing was recorded).
            "reported_headers": reported_headers,
            # Identities of the served answer, for the audit row's call→archive link.
            "key_hash": kh, "content_hash": newest.content_hash, "version": newest.version}


_ORG_USE_CHUNK_SIZE = 100  # Bound statement size and stay below SQLite's smaller parameter limits.


async def note_org_uses_in_transaction(db, uses: Iterable[tuple[int, str]]) -> None:
    """Count paid questions in the caller's transaction, without per-question round trips.

    Combine repeats before UPSERT: PostgreSQL cannot update the same conflict key twice in one
    statement. All chunks lock in the same Org/key order and commit together with the money;
    errors other than the expected unique-key race must still fail the caller's transaction.
    """
    from .models import ArchiveKeyOrg

    counts = Counter(uses)
    if not counts:
        return
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise RuntimeError(f"unsupported database dialect: {dialect}")
    now = _utcnow()
    rows = [dict(org_id=org_id, key_hash=key_hash, first_call_at=now, last_call_at=now,
                 calls=count)
            for (org_id, key_hash), count in sorted(counts.items())]
    for start in range(0, len(rows), _ORG_USE_CHUNK_SIZE):
        statement = insert(ArchiveKeyOrg).values(rows[start:start + _ORG_USE_CHUNK_SIZE])
        result = await db.execute(statement.on_conflict_do_update(
            index_elements=[ArchiveKeyOrg.org_id, ArchiveKeyOrg.key_hash],
            set_={"calls": ArchiveKeyOrg.calls + statement.excluded.calls,
                  "last_call_at": statement.excluded.last_call_at},
        ).returning(ArchiveKeyOrg).execution_options(populate_existing=True))
        # Refresh any mark already loaded by the caller.
        result.scalars().all()


async def note_org_use_in_transaction(db, org_id: int, key_hash: str) -> None:
    """Mark one paid question atomically with its caller's settlement."""
    await note_org_uses_in_transaction(db, [(org_id, key_hash)])


async def _object_may_be_gone(s, content_hash: str) -> bool:
    """In the recording transaction: whether row retention has started deleting this body's
    object (application/archive_retention.py). The pending row is read `FOR SHARE`, so a delete
    that has not marked it yet waits for this transaction and then finds the new snapshot; one
    that marked it already may have taken the object, so the snapshot keeps the bytes itself."""
    from sqlalchemy import select

    from .models import ArchiveObjectPending

    deleting = (await s.execute(
        select(ArchiveObjectPending.deleting)
        .where(ArchiveObjectPending.content_hash == content_hash)
        .with_for_update(read=True))).scalar()
    return bool(deleting)


_TOUCH_EVERY_S = 60.0
_MAX_TOUCHED = 4096
_touched: dict[str, float] = {}
_forced_touches: set[str] = set()   # keys with a forced touch in flight
_clock = time.monotonic


def _touch(key_hash: str, *, force: bool = False) -> None:
    """Note that a stored answer was actually wanted (last_requested_at) — fire-and-forget, the
    demand signal the refresh worker (PR 5) will read. A served hit is NOT a recording: it adds
    no snapshot and no change statistics, because nothing new was observed. `force` (a failed
    recording) skips the per-key throttle and the pending cap, but keeps one in flight per key:
    failures piling up on one key must not take every write slot waiting on its row."""
    if force and key_hash in _forced_touches:
        return
    now = _clock()
    if not force and now - _touched.get(key_hash, float("-inf")) < _TOUCH_EVERY_S:
        return
    if not force and len(_pending) >= _MAX_PENDING:
        return
    _touched.pop(key_hash, None)
    if len(_touched) >= _MAX_TOUCHED:
        for stale in [key for key, at in _touched.items() if now - at >= _TOUCH_EVERY_S]:
            del _touched[stale]
        if len(_touched) >= _MAX_TOUCHED:
            del _touched[next(iter(_touched))]
    _touched[key_hash] = now
    task = asyncio.create_task(asyncio.wait_for(_touch_write(key_hash), timeout=_STORE_TIMEOUT_S))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    if force:
        _forced_touches.add(key_hash)
        task.add_done_callback(lambda _: _forced_touches.discard(key_hash))


async def _touch_write(key_hash: str) -> None:
    try:
        from sqlalchemy import update

        from .infra.db import background_session_maker, commit_loss_tolerant
        from .models import ArchiveKey

        # The SAME semaphore `_store` takes. A touch is a smaller write, not a freer one: `_touch`
        # bounds only the pending SET (512), so without this a burst of served hits would put
        # hundreds of sessions against the background pool at once. What gets dropped then is
        # `last_requested_at` — the demand signal `prune_once` reads — so a burst of hits would make
        # exactly those keys look undemanded and eligible for stripping.
        async with _get_sem(), background_session_maker() as s:
            await s.execute(update(ArchiveKey).where(ArchiveKey.key_hash == key_hash)
                            .values(last_requested_at=_utcnow()))
            await commit_loss_tolerant(s)
    except asyncio.CancelledError:
        _touched.pop(key_hash, None)
        raise
    except Exception:  # noqa: BLE001
        _touched.pop(key_hash, None)
        _log.error("archive touch dropped", exc_info=True)


# The learner: AIMD timers on admitted results, applied inside the recorder.

TTL_FLOOR_S = 60
TTL_CEILING_S = 30 * 86400
TTL_NEVER = -1          # the key marked itself never-cache: changes on every fetch
_NEVER_AFTER = 4        # consecutive changed refetches (no stables) before self-marking


def learn(key, *, stable: bool, entry: dict[str, Any] | None) -> None:
    """One AIMD step on the key's timer. Grow slowly on stability (×1.5, capped), shrink fast on
    change (×0.5, floored). The vendor's declared ceiling always caps; a key that only ever
    changes marks itself TTL_NEVER and is never served again until a stable refetch resets it."""
    ceiling = TTL_CEILING_S
    cap = declared_max_age_s(entry)
    if cap is not None:
        ceiling = min(ceiling, cap)
    current = key.ttl_s if key.ttl_s > 0 else ttl_for(entry)
    if stable:
        key.ttl_s = min(int(current * 1.5), ceiling)
    elif key.change_seen >= _NEVER_AFTER and key.stable_seen == 0:
        key.ttl_s = TTL_NEVER
    else:
        key.ttl_s = max(int(current * 0.5), TTL_FLOOR_S)


# The refresh worker - serve mode only. A key EARNS refreshing; it is never entitled:
# refreshed only when its window is ≥80% consumed AND a caller asked for it since its last fetch.
# A refresh is treg's own vendor spend with no caller attached, so two brakes bound it — the
# per-provider daily call cap (archive_refresh_daily_cap; 0 disables) and the per-pass limit.
# Every refresh is an observation: it lands through the same _store, teaching the timer.

_REFRESH_PER_PASS = 10
_DUE_SHARE = 0.8


def worker_enabled() -> bool:
    return (serving() and get_settings().archive_refresh_daily_cap > 0
            and bool(serve_endpoints()) and 0 < get_settings().archive_serve_percent <= 100)


async def refresh_worker(client) -> None:
    """Run forever from lifespan, adsconv.worker's discipline: a bad pass must never kill the
    loop, and only cancellation ends it."""
    while True:
        try:
            done = await refresh_once(client)
            if done:
                _log.info("archive refresh: %d key(s) refreshed", done)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _log.warning("archive refresh pass failed", exc_info=True)
        await asyncio.sleep(get_settings().archive_refresh_interval_s)


async def refresh_once(client) -> int:
    """One pass: find due-and-demanded keys, re-ask each question on treg's platform key, and
    record the answers (origin="refresh"). Returns how many were refreshed."""
    if not worker_enabled():
        return 0
    from sqlalchemy import func, select

    from .domain.catalog import store as catalog_store
    from .infra.db import background_session_maker
    from .models import ArchiveKey, ArchiveSnapshot

    now = _utcnow()
    cat = catalog_store.load()
    async with background_session_maker() as s:
        candidates = (await s.execute(
            select(ArchiveKey)
            .where(*([ArchiveKey.endpoint_id.in_(serve_endpoints())] if serve_ids_only() else []),
                   ArchiveKey.ttl_s > 0,
                   ArchiveKey.req_url != "",
                   ArchiveKey.last_requested_at.is_not(None))
            .order_by(ArchiveKey.fetched_at))).scalars().all()
        # Today's refresh spend per provider — counted from the snapshots themselves, no extra
        # bookkeeping table to drift.
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        spent_rows = (await s.execute(
            select(ArchiveKey.provider, func.count(ArchiveSnapshot.id))
            .join(ArchiveSnapshot, ArchiveSnapshot.key_id == ArchiveKey.id)
            .where(ArchiveSnapshot.origin == "refresh", ArchiveSnapshot.fetched_at >= day_start)
            .group_by(ArchiveKey.provider))).all()
    spent = {provider: int(n) for provider, n in spent_rows}
    cap = get_settings().archive_refresh_daily_cap

    from .domain.catalog.results import has_result_rules

    refreshed = 0
    for key in candidates:
        if refreshed >= _REFRESH_PER_PASS:
            break
        if has_result_rules(key.endpoint_id) and key.result_state != "found":
            continue
        entry = cat.by_id.get(key.endpoint_id)
        if not storable(entry):
            continue  # judgment changed since recording — never refresh what may not be kept
        if not endpoint_served(key.endpoint_id, str((entry or {}).get("capability") or "")):
            continue  # a family/`*` allowlist is applied here, not in the query
        if key.scope:
            continue  # an org's or a connection's question: treg's key cannot re-ask it
        if stored_request_body(key.req_body)[1] is not None:
            continue  # the body's bytes are not on file: the question cannot be re-asked
        window = key.ttl_s if key.ttl_s > 0 else ttl_for(entry)
        for ceiling in (get_settings().archive_serve_max_age_s.get(key.endpoint_id),
                        volatile_max_age_s(entry)):
            if ceiling is not None:
                window = min(window, ceiling)
        age = (now - key.fetched_at).total_seconds()
        demanded = key.last_requested_at is not None and key.last_requested_at > key.fetched_at
        if age < window * _DUE_SHARE or not demanded:
            continue
        if spent.get(key.provider, 0) >= cap:
            continue
        if await _refresh_call(client, key):
            spent[key.provider] = spent.get(key.provider, 0) + 1
            refreshed += 1
    if refreshed:
        await drain()  # the recordings ARE this pass's output — land them before returning
    return refreshed


async def _refresh_call(client, key) -> bool:
    """Re-make one stored question on treg's own key. Injection reuses the ONE authoritative
    binding builder (oauth_providers.platform_bindings — moved there so this worker never
    imports api; the routers→api boundary forbids that chain); the key value resolves from
    settings exactly as the relay does it."""
    try:
        from . import oauth_providers
        from .application.call.evidence import platform_answer_mask
        from .infra.upstream import pathsegment

        provider = oauth_providers.get(key.provider)
        secret_value = get_settings().platform_key_for(key.provider)
        if provider is None or not secret_value:
            return False  # key withdrawn or provider de-listed — quietly not refreshable
        headers: dict[str, str] = dict(key.req_headers or {})  # replay what keyed the question
        params: list = []
        path_values: dict[str, str] = {}
        for binding in oauth_providers.platform_bindings(provider):
            value = get_settings().platform_credential(
                binding.get("platform_setting", ""), binding.get("account"))
            fmt = binding.get("format") or "{secret}"
            rendered = fmt.replace("{secret}", value) if value else fmt
            if binding.get("location") == "query":
                params.append((binding.get("name"), rendered))
            elif binding.get("location") == "path":
                path_values[binding.get("name", "")] = rendered
            else:
                headers[binding.get("name", "")] = rendered
        request_body, omitted = stored_request_body(key.req_body)
        if omitted is not None:
            return False
        url = pathsegment.fill(key.req_url, path_values)
        resp = await client.request(key.req_method or "GET", url, params=params or None,
                                    headers=headers, content=request_body)
        body = resp.content
        if not (200 <= resp.status_code < 300):
            _log.warning("archive refresh got %s for %s", resp.status_code, key.endpoint_id)
            return False
        body = platform_answer_mask(key.provider).answer(body)
        record(method=key.req_method or "GET", endpoint_id=key.endpoint_id,
               provider=key.provider, url=key.req_url, caller_body=request_body or b"",
               headers=dict(key.req_headers or {}), status_code=resp.status_code,
               media_type=resp.headers.get("content-type", ""), body=body, origin="refresh",
               response_headers=resp.headers)
        return True
    except Exception:  # noqa: BLE001 — one dead key must not stop the pass
        _log.warning("archive refresh call failed for %s", key.endpoint_id, exc_info=True)
        return False
