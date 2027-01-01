"""Idempotency state for proxied calls."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, or_, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import archive
from ...config import get_settings
from ...domain.catalog import store as catalog_store
from ...infra import kv
from ...infra.object_store import ObjectStoreError, failure_reason
from ...infra.db import (
    background_session_maker, is_connection_lost, is_db_busy, is_recovery_conflict, read_session_maker, session_maker,
)
from ...domain.identity.access import Caller
from ...models import AsyncTaskRecord, CallCharge, CallRecord, Hold, IdempotentCall, LedgerEntry
from ...timeutil import utcnow_naive
from .. import media
from .types import IdempotencyFailed, IdempotentReplay

if TYPE_CHECKING:
    from .intake import CallMeta


IDEMPOTENCY_WINDOW_S = 24 * 3600   # retries happen in seconds; a day is generous and easy to reason about
IDEMPOTENCY_HEADER = "idempotency-key"
IDEMPOTENCY_SWEEP_BATCH = 100  # expired labels one claim reclaims; the rest go with later calls
# A pending claim is a LEASE owned by one call (`call_ref`). The owner renews it every
# IDEMPOTENCY_LEASE_RENEW_S while it runs (`_hold_claim_lease`), so `created_at` older than
# IDEMPOTENCY_STALE_PENDING_S means the owner stopped: its process died, or the bookkeeping that
# marks the claim done or releases it failed (a pool timeout). Such a claim is closed with a stored
# terminal answer rather than answering 409 for the whole window; see `_resolve_stale_claim`.
IDEMPOTENCY_LEASE_RENEW_S = 5 * 60
IDEMPOTENCY_STALE_PENDING_S = 3 * IDEMPOTENCY_LEASE_RENEW_S
# A keyed call on the team's allowance has no hold to show it is running, so it keeps a mark in
# the shared store instead, renewed with its lease. Outlives one missed renewal; gone well before
# the lease reads stale when the process that set it has died.
IN_FLIGHT_MARK_MS = 2 * IDEMPOTENCY_LEASE_RENEW_S * 1000
_POOL_RETRY_PAUSE_S = 0.5  # the settle retry's pause (settle.py); one retry, fresh session

_IDEM_MAX_KEY = 200

# A large answer is kept in object storage, one object per claim: no other row can name it, so an
# erasure deletes it without looking for other users. `<prefix>/<random>/<sha256 of the body>`.
ANSWER_OBJECT_PREFIX = "retry-answers"
_OBJECT_PUT_TIMEOUT_S = 5.0
_OBJECT_READ_TIMEOUT_S = 5.0
_OBJECT_READ_ATTEMPTS = 2
_STORING_MAX_BYTES = 64 * 1024 * 1024  # answers waiting for their upload; past it they go to the row
MAX_STORING_WRITES = 1   # `BACKGROUND_CONSUMERS` holds one slot for it
_storing: set[asyncio.Task] = set()
_storing_bytes = 0
_storing_writes: asyncio.Semaphore | None = None
_storing_writes_loop = None


def _idempotency_key(raw_header: str | None) -> str:
    """The caller's label for this request, or "" when they sent none.

    Only ever the client's. A server-invented key — hashing the URL and body, say — would silently
    collapse two calls a caller genuinely MEANT to make twice, and "do this again" is a legitimate
    thing to ask of an API. No header means today's behaviour exactly: no lookup, no storage.
    """
    return (raw_header or "").strip()[:_IDEM_MAX_KEY]


_IDEM_SCOPE_SEP = "\x1f"


def _scoped_idempotency_key(
    key: str, meta: CallMeta, *, pinned_tags: dict | None = None, end_user: str = "",
) -> str:
    """The caller's label, PARTITIONED by the primary tag.

    A reselling builder runs every one of their users through one token, so two of them will both
    reach for `retry-1` — and `IdempotentCall` is unique on (membership_id, key), which would serve
    the second user the FIRST one's stored response body. That is the cross-tenant leak the table was
    built to prevent, reappearing one level down.

    Folding the value into the stored key partitions retries exactly as widening the unique constraint
    would, with no migration: `uq_idem_caller_key` is declared in `__table_args__`, so SQLAlchemy emits
    it as a table CONSTRAINT inside CREATE TABLE — Postgres could drop it, sqlite could not without
    rebuilding the table. Every access site keeps querying by (membership_id, key) and simply receives
    this value.

    The primary caller-asserted dimension still partitions unpinned callers. An enforced pin is
    additionally part of the namespace: changing any pin must not expose an earlier cached body.
    """
    if not key:
        return key
    scoped = f"{meta.primary_val}{_IDEM_SCOPE_SEP}{key}" if meta.primary_val else key
    if end_user:
        # A control character no tag value may carry: `customer=end_user:x` can never reach it.
        scoped = f"\x1eend_user\x1e{end_user}{_IDEM_SCOPE_SEP}{scoped}"
    if pinned_tags:
        pins = json.dumps(pinned_tags, sort_keys=True, separators=(",", ":"))
        return f"pins:{pins}{_IDEM_SCOPE_SEP}{scoped}"
    return scoped


def _idem_display(key: str) -> str:
    """The label as the CALLER wrote it — error messages must not echo our internal scoping."""
    return key.rsplit(_IDEM_SCOPE_SEP, 1)[-1]


def _request_fingerprint(method: str, rest: str, body: bytes, query: str = "",
                         variant: str | None = None) -> str:
    """What the label was used FOR, so reusing it on a different request can be caught.

    A client that reuses one label for two different requests has a bug. Quietly returning the first
    answer would hide it, and the caller would be left wondering why their second call returned
    somebody else's data. Refusing loudly is the useful behaviour, and it is what Stripe does.

    The QUERY STRING is part of the request. It was missing here at first, and since most catalog
    calls are GETs that carry all their arguments in the query, that made the check almost inert: two
    genuinely different lookups under one label matched, and the second was answered with the first
    one's data instead of the 422 this function exists to raise.

    The surface a label was taken on (`/call/` or `/table/`) is checked beside it, from
    `IdempotentCall.surface`, not hashed into it (`_replay_idempotent`).

    The route variant (`:pro`, `:flash`, or `X-Treg-Route`, normalized) is hashed in: the suffix is
    gone from `rest` by now, and a `:pro` call must not be answered from a default call's answer. A call
    without one hashes as it always did, so labels taken before variants still replay.
    """
    return _fingerprint(method, rest, _canonical_json(body), query, variant)


def _raw_request_fingerprint(method: str, rest: str, body: bytes, query: str = "",
                             variant: str | None = None) -> str:
    """The fingerprint of the body's exact bytes, as labels taken before `_canonical_json` stored it."""
    return _fingerprint(method, rest, body, query, variant)


def _fingerprint(method: str, rest: str, body: bytes, query: str, variant: str | None = None) -> str:
    h = hashlib.sha256()
    h.update(method.upper().encode())
    h.update(b"\0")
    h.update(rest.encode())
    h.update(b"\0")
    h.update((query or "").encode())
    h.update(b"\0")
    h.update(body or b"")
    if variant:
        h.update(b"\0variant=")
        h.update(variant.encode())
    return h.hexdigest()


class _NotCanonical(ValueError):
    pass


def _unique_pairs(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise _NotCanonical("duplicate key")
    return out


def _exact_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or repr(value) != text:
        raise _NotCanonical("float spelling")
    return value


def _no_constant(text: str):
    raise _NotCanonical(text)


def _exact_int(text: str) -> int:
    if text == "-0":
        raise _NotCanonical(text)
    return int(text)


# The parse runs on the event loop; past this a body keeps the byte-for-byte comparison.
_CANONICAL_MAX_BYTES = 256 * 1024


def _canonical_json(body: bytes) -> bytes:
    """A JSON body's meaning rather than its spelling: a retry that serializes the same object with
    its keys in another order, or with other whitespace, is the same request. A body whose parse
    could merge two different requests (a duplicate key, `-0`, a number a float does not spell back
    exactly, NaN or Infinity), a body over `_CANONICAL_MAX_BYTES` and any non-JSON body are compared
    byte for byte."""
    if not body or len(body) > _CANONICAL_MAX_BYTES or body.lstrip()[:1] not in (b"{", b"["):
        return body
    try:
        parsed = json.loads(body, object_pairs_hook=_unique_pairs, parse_float=_exact_float,
                            parse_int=_exact_int, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return body
    return json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode()


_IN_PROGRESS_RETRY_S = 5


def _in_progress(key: str, call_ref: str | None) -> IdempotencyFailed:
    """The 409 for a label whose first call is still running. It names that call, so a caller whose
    client gave up can find its answer instead of paying for the work again."""
    return IdempotencyFailed(
        "idempotency_in_progress", status_code=409, retry_after_s=_IN_PROGRESS_RETRY_S,
        detail={"error": "idempotency_in_progress", "call_id": call_ref or None,
                "message": (f"a call with Idempotency-Key {_idem_display(key)!r} is still in progress. "
                            "Retry with the same key shortly to receive its answer without a second "
                            "charge; `call_id` names that call"
                            + (f" (GET /calls/{call_ref}/result once it is done)." if call_ref else "."))})


async def _lost_claim(key: str, fingerprint: str, caller: Caller, db: AsyncSession, *,
                      raw_fingerprint: str | None = None, surface: str | None = None) -> IdempotencyFailed:
    """What a request that lost the race to claim this caller's label is told, from the row that won:
    the 422 mismatch when the winner is another request or surface, else that it is in progress
    and which call holds it."""
    row = (await db.execute(select(IdempotentCall).where(
        IdempotentCall.membership_id == caller.membership.id,
        IdempotentCall.key == key))).scalar_one_or_none()
    if row is not None:
        _check_same_request(row, key, fingerprint, raw_fingerprint, surface)
    return _in_progress(key, row.call_ref if row is not None else None)


def _check_same_request(row: IdempotentCall, key: str, fingerprint: str, raw_fingerprint: str | None,
                        surface: str | None) -> None:
    """Raise the 422 mismatch unless `row` holds this same request on this same surface.

    A `/table/` caller receives a reshaped answer, so a label taken on one surface never replays on
    the other: its call id would name an answer that caller never saw. A label taken before the
    surface was kept (NULL) cannot say which, and replays as it always did rather than turning a
    retry of a call already made into a new paid one; such labels expire within the window."""
    crossed = row.surface is not None and row.surface != _surface(surface)
    if crossed or (row.request_fingerprint and row.request_fingerprint not in (fingerprint, raw_fingerprint)):
        raise IdempotencyFailed(
            "idempotency_mismatch", status_code=422,
            detail=(f"Idempotency-Key {_idem_display(key)!r} was already used for a different request. Use a new key, or "
                    f"repeat the original request exactly."))


async def _replay_idempotent(key: str, fingerprint: str, caller: Caller,
                             db: AsyncSession, *, raw_fingerprint: str | None = None,
                             surface: str | None = None) -> IdempotentReplay | None:
    """The stored answer for this caller's label, or None if there is nothing to replay.

    Returns a real response, so the provider is never reached and no money moves. That is the whole
    point: merely skipping the second CHARGE would still make the second upstream call, which means
    still paying the provider and simply absorbing the double cost ourselves.
    """
    row = (await db.execute(select(IdempotentCall).where(
        IdempotentCall.membership_id == caller.membership.id,
        IdempotentCall.key == key))).scalar_one_or_none()
    if row is None:
        return None
    if row.expires_at < datetime.now(timezone.utc).replace(tzinfo=None):
        # Past its window: the label is free again, and the call proceeds normally.
        await db.delete(row)
        await db.commit()
        return None
    _check_same_request(row, key, fingerprint, raw_fingerprint, surface)
    if (row.status != "done" and row.call_ref
            and row.created_at < _utcnow() - timedelta(seconds=IDEMPOTENCY_STALE_PENDING_S)):
        resolved = await _resolve_stale_claim(row, caller, db)
        if resolved is not None:
            return resolved
    if row.status != "done" or row.response_status is None:
        # Still in flight. The first call is talking to the provider right now; telling the caller to
        # retry is honest and cheap, and it is what stops the second one duplicating the spend.
        raise _in_progress(key, row.call_ref)
    # A trimmed row names its archive entry, and a large answer its object, instead of carrying
    # bytes. Not read here: this runs
    # inside the request's session, and the read can go to object storage.
    trimmed = row.response_body is None and bool(row.archive_content_hash)
    # A body wins over the object's name: a build that does not know the column erases by body alone.
    object_name = row.response_object if row.response_body is None else None
    return IdempotentReplay(
        body=row.response_body or b"",
        answer_copy=row.response_body is None and not trimmed and not object_name and 200 <= row.response_status < 300,
        object_name=object_name,
        archive=(row.archive_key_hash or "", row.archive_content_hash or "") if trimmed else None,
        status_code=row.response_status,
        media_type=row.response_media_type or "application/json",
        charged_micro=row.charged_micro,
        # The ORIGINAL call's id: a retry must resolve to the row that actually holds the
        # money, not to a fresh reference for work that never happened.
        call_ref=row.call_ref or "",
        route_variant=row.route_variant,
    )


def _surface(surface: str | None) -> str:
    """The surface a label is kept under: `call` for `/call/` (whose `CallInput.surface` is None)."""
    return surface or "call"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _owned(membership_id: int, key: str, call_ref: str):
    """The WHERE clause every owner write carries: a claim taken over by another call is not ours."""
    return (IdempotentCall.membership_id == membership_id, IdempotentCall.key == key,
            IdempotentCall.call_ref == call_ref)


async def _money_of(db: AsyncSession, org_id: int, call_ref: str, since: datetime,
                    until: datetime) -> dict:
    """What one call and every child it spawned did with money, from the hold and ledger tables.

    A call's money lives under ids prefixed by its call_ref: its own hold, `:overflow`, routed
    children `:r{n}` and their polls, hub steps `:s{n}` and the hub `:price`. uuid hex carries no
    LIKE wildcard. The LIKE cannot use an index under a non-C collation, so the ledger read is
    bounded to the owner's lifetime on `(org_id, created_at)`: from the claim to one renewal past
    its last lease renewal. The only money that can move after that is an async task's worker
    settling or releasing it, so the tasks the owner started in its lifetime are found the same
    way and their ledger rows read by exact call id, with no time bound: a still-pending task is
    money in flight, and a late settle is a charge.

    A call on the team's allowance has no hold of its own: its charge is a `CallCharge` row until a
    fold turns it into its settle entry, deleting the row in the same transaction. Until then the
    amount is what the team owes, not what its credit paid, so a queued charge is money in flight.
    The row is read before the ledger, so a fold committing in between leaves the settle to be
    found. A backlog can push the fold past the owner's lifetime, so the owner's own entries are
    also read past it, by exact id.
    """
    def mine(col):
        return or_(col == call_ref, col.like(f"{call_ref}:%"))
    # The allowance call's stand-in for its hold (`IN_FLIGHT_MARK_MS`), read before the database:
    # the mark is cleared only once the charge is written, so one gone by now left its charge to
    # be found below. Unread is not proof the owner stopped.
    marked = await kv.store().call_in_flight(call_ref) if kv.configured() else False
    open_hold = (await db.execute(select(Hold.id).where(
        Hold.org_id == org_id, mine(Hold.id)).limit(1))).first() is not None
    queued = set((await db.execute(select(CallCharge.call_id).where(
        CallCharge.org_id == org_id, mine(CallCharge.call_id)))).scalars())
    rows = list((await db.execute(select(
        LedgerEntry.kind, LedgerEntry.amount_micro, LedgerEntry.call_id).where(
        LedgerEntry.org_id == org_id, LedgerEntry.created_at >= since, LedgerEntry.created_at <= until,
        mine(LedgerEntry.call_id)))).all())
    tasks = (await db.execute(select(AsyncTaskRecord.call_id, AsyncTaskRecord.status).where(
        AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.created_at >= since,
        AsyncTaskRecord.created_at <= until, mine(AsyncTaskRecord.call_id)))).all()
    if any(status == "pending" for _, status in tasks):
        open_hold = True  # a task's hold is its worker's until it resolves
    # Past the lifetime only by exact id, which the call_id index serves: the tasks' late settles,
    # and the folds of the owner and of every routed child it could have had, which a backlog can
    # push past it (a fold deletes the queued row it settles).
    late_ids = list({call_ref, *queued, *(task_id for task_id, _ in tasks),
                     *_routed_child_ids(call_ref)})
    rows += (await db.execute(select(
        LedgerEntry.kind, LedgerEntry.amount_micro, LedgerEntry.call_id).where(
        LedgerEntry.call_id.in_(late_ids), LedgerEntry.created_at > until))).all()
    settled = {cid for kind, _, cid in rows if kind == "settle"}
    if queued - settled:
        open_hold = True
    # The mark matters only while the ledger cannot speak for the owner. An entry of its own (a
    # reserve: it took a hold; a settle: its allowance charge is folded) or of a hub child (a hub
    # run's steps never take the allowance) puts all its money in the database, so a store that
    # cannot answer does not keep its claim waiting. An overflow child's or a routed child's
    # entries do not: the parent's own charge, or another routed child's, may still be unwritten.
    if marked is not False and not any(_speaks_for(call_ref, cid) for _, _, cid in rows):
        open_hold = True
    # settle entries are negative (money leaving)
    return {"in_flight": open_hold, "charged": -sum(amount for kind, amount, _ in rows if kind == "settle")}


def _routed_child_ids(call_ref: str) -> list[str]:
    """Every id a routed child of `call_ref` can carry: an attempt `rN` (N a candidate's place in
    its plan, which never holds more than its capability's endpoints), the checks `v`, `v2`
    and `v3` (`route.MAX_WEAK_FALLBACKS` + 1; `v4` an upgraded answer's), the upgrade `u`, and the attempts of a routed check or upgrade."""
    width = _routed_width()
    attempts = [f"r{n}" for n in range(width)]
    nested = ("v", "v2", "v3", "v4", "u")
    return [f"{call_ref}:{child}" for child in (
        *attempts, *nested, *(f"{via}:{a}" for via in nested for a in attempts))]


def _routed_width() -> int:
    catalog = catalog_store.load()
    routed = {e["capability"] for e in catalog.by_id.values() if e.get("kind") == "routed"}
    return max((len(catalog.for_capability(cap)) for cap in routed), default=0)


_ROUTED_OR_OVERFLOW = re.compile(r"r\d+(?:\.\d+)*|v\d*|u|overflow")


def _speaks_for(call_ref: str, cid: str) -> bool:
    """Whether a ledger entry under `cid` shows the owner's money is all in the database."""
    if cid == call_ref:
        return True
    child = cid[len(call_ref) + 1:].split(":", 1)[0]
    return not _ROUTED_OR_OVERFLOW.fullmatch(child)


async def _resolve_stale_claim(row: IdempotentCall, caller: Caller, db: AsyncSession):
    """Close an abandoned lease with a stored terminal answer; never run the key again.

    An open hold or a pending async task means the owner or its worker is not done: 409 (None
    here). Otherwise the answer is a stored 410, so every later retry gets the same reply:
    `idempotency_response_lost` with the charge when the owner's money shows one (the answer was
    paid for but not kept), else `idempotency_outcome_unknown`. The claim is never handed to a new
    call: a lease that stopped renewing does not prove its owner stopped, and a second run under
    the same key is exactly the double charge this table exists to prevent. A new key calls again.

    The write is a compare-and-swap on the lease as read (owner AND `created_at`): a renewal or
    another retry in between wins, and this one answers 409 on the fresh state.
    """
    started = row.expires_at - timedelta(seconds=IDEMPOTENCY_WINDOW_S)
    lifetime_end = row.created_at + timedelta(seconds=IDEMPOTENCY_LEASE_RENEW_S + 60)
    money = await _money_of(db, caller.org_id, row.call_ref, started, lifetime_end)
    if money["in_flight"]:
        return None
    label, owner, charged = _idem_display(row.key), row.call_ref, max(0, money["charged"])
    if charged:
        detail = {"error": "idempotency_response_lost", "call_id": owner, "charged_micro": charged,
                  "message": (f"the call with Idempotency-Key {label!r} completed and was charged, but "
                              f"its response was not retained. GET /calls/{owner}/result may still "
                              "have it; send a new key to call again.")}
    else:
        detail = {"error": "idempotency_outcome_unknown", "call_id": owner,
                  "message": (f"the call with Idempotency-Key {label!r} stopped before its outcome was "
                              f"recorded and may have reached the provider. GET /calls/{owner} shows "
                              "what it cost; send a new key to call again.")}
    body = json.dumps({"detail": detail}, separators=(",", ":")).encode()
    won = (await db.execute(update(IdempotentCall).where(
        IdempotentCall.id == row.id, IdempotentCall.status == "pending",
        IdempotentCall.call_ref == owner, IdempotentCall.created_at == row.created_at,
    ).values(status="done", response_status=410, response_body=body,
             response_media_type="application/json", charged_micro=charged,
    # A lost swap must not paint the loaded row as done: the caller re-reads it as a 409.
    ).execution_options(synchronize_session=False))).rowcount == 1
    await db.commit()
    if not won:
        return None
    logging.getLogger("treg.idempotency").warning(
        "idempotency claim %s: owner %s abandoned it; stored 410 %s", label, owner, detail["error"])
    return IdempotentReplay(body=body, status_code=410, media_type="application/json",
                            charged_micro=charged, call_ref=owner)


async def _with_pool_retry(work):
    """One retry after a pool timeout, on a fresh session: the settle retry's shape. A saturated
    pool is the usual reason bookkeeping fails, and a failed write here strands a claim."""
    try:
        return await work()
    except Exception as exc:
        if not is_db_busy(exc):
            raise
        await asyncio.sleep(_POOL_RETRY_PAUSE_S)
        return await work()


async def _renew_claim_lease(claim: tuple[int, str, str]) -> None:
    """Refresh the owner's lease. Never raises: a missed renewal only shortens the lease."""
    membership_id, key, call_ref = claim

    async def _renew() -> None:
        async with session_maker() as db:
            await db.execute(update(IdempotentCall).where(
                *_owned(membership_id, key, call_ref), IdempotentCall.status == "pending",
            ).values(created_at=_utcnow()))
            await db.commit()

    try:
        await _with_pool_retry(_renew)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("treg.idempotency").warning(
            "could not renew idempotency claim %s: %s", _idem_display(key), exc)


async def _hold_claim_lease(state) -> None:
    """Renew `state.idem_claim` until the request drops it; the caller cancels this task on exit.
    The owner's in-flight mark is renewed with it, when it has one: a lease the database could not
    renew still reads as running."""
    while True:
        await asyncio.sleep(IDEMPOTENCY_LEASE_RENEW_S)
        claim = getattr(state, "idem_claim", None)
        if not claim:
            return
        if kv.configured():
            await kv.store().renew_call_in_flight(claim[2], IN_FLIGHT_MARK_MS)
        await _renew_claim_lease(claim)


async def mark_in_flight(call_ref: str) -> bool:
    """Mark a keyed call on the allowance as running; False when the store did not take it, and
    the call then keeps a hold of its own. Without the shared store the mark would live in this
    process only, where a stale claim never reads it (`_money_of`), so it is never set."""
    if not kv.configured():
        return False
    return await kv.store().mark_call_in_flight(call_ref, IN_FLIGHT_MARK_MS)


async def clear_in_flight(call_ref: str) -> None:
    """Remove the mark of a call that did not take the allowance. A call that did hands its mark
    to the charge writer (`allowance.finish`)."""
    await kv.store().clear_call_in_flight(call_ref)


async def _read_answer_object(name: str) -> bytes | None:
    """The bytes of one stored answer; None when the object is gone or is not the answer its name
    hashes. Raises `ObjectStoreError` when the store did not say."""
    store = media.store()
    if store is None:
        raise ObjectStoreError("store_unavailable")
    for attempt in range(_OBJECT_READ_ATTEMPTS):
        try:
            async with asyncio.timeout(_OBJECT_READ_TIMEOUT_S):
                body = await store.get_named(name)
            break
        except (ObjectStoreError, TimeoutError) as exc:
            if attempt + 1 == _OBJECT_READ_ATTEMPTS:
                raise ObjectStoreError(failure_reason(exc)) from None
    if body is None or hashlib.sha256(body).hexdigest() != name.rpartition("/")[2]:
        return None
    return body


async def _replay_from_object(replay: IdempotentReplay, key: str) -> IdempotentReplay:
    try:
        body = await _read_answer_object(replay.object_name)
    except ObjectStoreError as exc:
        # The answer is still there, so this is not the 410 below, which tells the caller to pay
        # for the work again under a new key.
        logging.getLogger("treg.idempotency").warning("stored answer unreadable: %s", exc.reason)
        raise IdempotencyFailed(
            "idempotency_response_unavailable", status_code=503, retry_after_s=_IN_PROGRESS_RETRY_S,
            detail={"error": "idempotency_response_unavailable", "call_id": replay.call_ref,
                    "message": (f"the call with Idempotency-Key {_idem_display(key)!r} completed, but its "
                                "stored response cannot be read right now. Retry with the same key "
                                "shortly to receive it without a second charge.")}) from None
    return lost_replay(replay, key) if body is None else replace(replay, body=body, object_name=None)


async def resolve_archived_replay(replay: IdempotentReplay, key: str) -> IdempotentReplay:
    """An answer its row does not carry, read back from its own object or from the archive (both
    hash-checked). Call it with NO session held: `archive.answer_bytes` takes its own short
    session, then reads object storage. When the bytes are gone the answer is the same 410 as an
    answer never kept; the key is not run again, which would be a second charge. Raises only the
    503 of an object the store could not serve just now."""
    if replay.object_name is not None:
        return await _replay_from_object(replay, key)
    if replay.archive is None:
        return replay
    try:
        body = await archive.answer_bytes(*replay.archive)
    except Exception:  # a failed read is the 410 below, never a 500
        logging.getLogger("treg.idempotency").warning(
            "idempotency %s: archived answer unreadable", _idem_display(key), exc_info=True)
        body = None
    if body is not None:
        return IdempotentReplay(body=body, status_code=replay.status_code, media_type=replay.media_type,
                                charged_micro=replay.charged_micro, call_ref=replay.call_ref,
                                route_variant=replay.route_variant)
    return lost_replay(replay, key)


async def open_answer_replay(replay: IdempotentReplay, org_id: int):
    """Open the paid bytes only after intake has closed the claim session."""
    try:
        row = await media.find_answer(replay.call_ref, org_id=org_id)
        if row is not None and (chunks := await media.open_body(row)) is not None:
            return row.size, chunks
    except Exception as exc:  # noqa: BLE001 - unreadable copies replay as 410
        logging.getLogger("treg.idempotency").warning("answer copy unreadable: %s", type(exc).__name__)
    return None


def lost_replay(replay: IdempotentReplay, key: str) -> IdempotentReplay:
    detail = {"error": "idempotency_response_lost", "call_id": replay.call_ref,
              "charged_micro": replay.charged_micro,
              "message": (f"the call with Idempotency-Key {_idem_display(key)!r} completed and was charged, "
                          f"but its response could not be read back. GET /calls/{replay.call_ref}/result may "
                          "still have it; send a new key to call again.")}
    return IdempotentReplay(body=json.dumps({"detail": detail}, separators=(",", ":")).encode(),
                            status_code=410, media_type="application/json",
                            charged_micro=replay.charged_micro, call_ref=replay.call_ref)


async def _release_idempotent_claim(claim: tuple[int, str, str] | None) -> None:
    """Drop a claim this request took and never completed, so the label is usable again at once.

    Does nothing when there is no claim, which is every request that sent no key. Never raises: this
    runs while an error is already being returned.
    """
    if not claim:
        return
    membership_id, key, call_ref = claim

    async def _drop() -> None:
        async with session_maker() as db:
            await db.execute(delete(IdempotentCall).where(
                *_owned(membership_id, key, call_ref), IdempotentCall.status == "pending"))
            await db.commit()

    try:
        await _with_pool_retry(_drop)
    except Exception as exc:
        logging.getLogger("treg.idempotency").error(
            "could not release idempotency claim %s: %s", key, exc, exc_info=True)


async def _claim_idempotent(key: str, fingerprint: str, rest: str, caller: Caller,
                            db: AsyncSession, *, call_ref: str, surface: str | None = None) -> bool:
    """Take the label for this caller, or report that somebody else already has it.

    The pending row IS the lock. It goes in before the upstream call, so a concurrent retry loses the
    insert on `(membership_id, key)` and is told to wait rather than duplicating the spend. It
    carries the owner's `call_ref` from the start: every later write is fenced on it, and a stale
    claim is resolved from that call's money.
    """
    # Opportunistically release this caller's expired labels. The hourly worker additionally
    # cleans completed answers for callers who never return; see prune_expired_idempotency.
    #
    # The label being reused is freed by `_replay_idempotent`, which deletes that one expired row
    # before this runs; this sweep reclaims the caller's OTHER expired labels. It deletes only rows
    # it can lock (SKIP LOCKED, bounded): a concurrent batch from one member would otherwise queue
    # every request on the same expired rows. A row skipped is one a concurrent request is deleting
    # or finishing; the next call sweeps whatever is left.
    expired = (select(IdempotentCall.id).where(
        IdempotentCall.membership_id == caller.membership.id,
        IdempotentCall.expires_at < datetime.now(timezone.utc).replace(tzinfo=None))
        .limit(IDEMPOTENCY_SWEEP_BATCH).with_for_update(skip_locked=True))
    await db.execute(delete(IdempotentCall).where(IdempotentCall.id.in_(expired)))

    row = IdempotentCall(
        org_id=caller.org_id, membership_id=caller.membership.id, key=key, call_ref=call_ref,
        request_fingerprint=fingerprint, endpoint_id=rest[:200], surface=_surface(surface), status="pending",
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
        + timedelta(seconds=IDEMPOTENCY_WINDOW_S))
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return False
    return True


def _too_large_note(key: str, call_ref: str, charged_micro: int, size: int) -> tuple[bytes, int, str]:
    """What a retry gets instead of an answer over the archive's size limit (`archive_max_body_bytes`).

    The caller already received the full answer; only the retry copy is dropped. A 410, never a new
    run: running the key again is the double charge this table prevents. Without the limit every
    body was kept whole for 24 h, however large.
    """
    detail = {"error": "idempotency_response_too_large", "call_id": call_ref, "charged_micro": charged_micro,
              "size_bytes": size,
              "message": (f"the call with Idempotency-Key {_idem_display(key)!r} completed and was charged, "
                          f"but its response ({size} bytes) is over treg's retry size limit, so it was "
                          "not kept for replay. Send a new key to call again.")}
    return json.dumps({"detail": detail}, separators=(",", ":")).encode(), 410, "application/json"


_RECEIPT_ERRORS = frozenset({
    "idempotency_response_too_large",
    "idempotency_response_not_retained",
    "idempotency_response_lost",
    "idempotency_outcome_unknown",
})


def is_idempotency_receipt(status_code: int, body: bytes) -> bool:
    """Whether a stored replay is one of treg's own 410 receipts rather than a provider answer."""
    if status_code != 410 or not body:
        return False
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        return False
    return isinstance(detail, dict) and (
        detail.get("error") in _RECEIPT_ERRORS or detail == ERASED_REPLAY_DETAIL)


def _not_retained_note(call_ref: str, charged_micro: int) -> tuple[bytes, int, str]:
    """Keep the claim and charge when an upstream response cannot be retained."""
    detail = {"error": "idempotency_response_not_retained", "call_id": call_ref,
              "charged_micro": charged_micro,
              "message": "the provider response was not retained for replay. Send a new key to call again."}
    return json.dumps({"detail": detail}, separators=(",", ":")).encode(), 410, "application/json"


async def _store_idempotent(key: str, caller: Caller, *, status_code: int, body: bytes,
                            media_type: str, charged_micro: int, metered: bool,
                            call_ref: str, terminal: bool = False, answer_copy: bool = False,
                            response_retention_forbidden: bool = False,
                            free_failure: bool = False, route_variant: str | None = None) -> None:
    """Remember a metered success, a billed direct failure, or an explicitly terminal failure.

    Metered calls keep their answer when successful or charged. A team calling on its OWN key is
    billed by the provider, not by us, so its ordinary response is not kept. When retention is
    forbidden, every kept call stores a 410 receipt instead of a response body, including an
    own-key success. Uncharged failures are not retained, because no charge landed and the caller
    should be free to retry.
    A 2xx that fails the endpoint's `expect` rule is such a failure (`free_failure`) only once
    its settlement committed at zero; one charged, or whose settlement is unconfirmed, is kept, so
    a retry cannot repeat a charge.
    A routed waterfall or hub run may already have settled paid children before its terminal
    failure; `terminal=True` retains that exact failure so a retry cannot repeat those charges.

    Anything else drops the claim, which frees the label immediately rather than making the caller
    wait out the window before they can try again.

    A 2xx answer of `idempotency_object_min_bytes` or more goes to object storage and the row names it.
    This does not wait for that upload: until the row is finished the claim stays pending, so a
    retry meanwhile gets the 409 and never a second run. A process that dies first leaves a stale
    claim, closed as any other (`_resolve_stale_claim`). When the upload fails the row carries the bytes.

    Never raises: the caller already has their answer, and a bookkeeping failure must not turn a
    served call into a 500. Its own session, because the request's may be mid-rollback. Fenced on
    `call_ref`: a claim another call took over is left alone.
    """
    keep = ((metered or response_retention_forbidden)
            and (200 <= status_code < 300 or terminal or charged_micro > 0)
            and not free_failure)
    owned = (*_owned(caller.membership.id, key, call_ref), IdempotentCall.status == "pending")
    if keep and response_retention_forbidden:
        body, status_code, media_type = _not_retained_note(call_ref, charged_micro)
    elif keep and answer_copy:
        # NULL without an archive pointer names the full answer by call_ref. A genuine
        # empty upstream response is stored as b""; spool evidence is never an answer.
        body = None
    elif keep and len(body) > get_settings().archive_max_body_bytes:
        body, status_code, media_type = _too_large_note(key, call_ref, charged_micro, len(body))

    async def _finish(object_name: str | None = None, *, later: bool = False) -> bool:
        """Whether a claim was there to finish; True when that is not known."""
        async def _write() -> int:
            # A write after the upload is background work: it must not take a request's connection.
            async with (background_session_maker if later else session_maker)() as db:
                if not keep:
                    done = await db.execute(delete(IdempotentCall).where(*owned))
                else:
                    done = await db.execute(update(IdempotentCall).where(*owned).values(
                        status="done", response_status=status_code,
                        response_body=None if object_name else body, response_object=object_name,
                        response_media_type=media_type or "application/json",
                        charged_micro=charged_micro, route_variant=route_variant))
                    if later and not done.rowcount:
                        # Erased during the upload: the receipt still says what the call cost.
                        await db.execute(update(IdempotentCall).where(
                            *_owned(caller.membership.id, key, call_ref), IdempotentCall.response_status == 410,
                            IdempotentCall.charged_micro == 0,
                        ).values(charged_micro=charged_micro, route_variant=route_variant))
                await db.commit()
                return done.rowcount

        try:
            return bool(await _with_pool_retry(_write))
        except Exception as exc:
            logging.getLogger("treg.idempotency").error(
                "could not record idempotency key %s: %s", key, exc, exc_info=True)
            return True

    # Only a 2xx: a receipt or a routed failure is a short text that the row can carry.
    if keep and body and 200 <= status_code < 300 and _goes_to_object_storage(len(body)):
        _start_storing(body, _finish)
    else:
        await _finish()


def validate_configuration() -> None:
    """Startup check, as `media.validate_configuration`."""
    if get_settings().idempotency_object_min_bytes and media.store() is None:
        raise RuntimeError("idempotency_object_min_bytes is set but the archive object store is not configured")


def _goes_to_object_storage(size: int) -> bool:
    least = get_settings().idempotency_object_min_bytes
    return 0 < least <= size and _storing_bytes + size <= _STORING_MAX_BYTES and media.store() is not None


def _start_storing(body: bytes, finish) -> None:
    """Upload `body` off the request path, then `finish` with the object's name, or with None when the
    upload failed. An empty context, so the task keeps no reference to the call's opened
    credentials. `drain` waits for it at shutdown."""
    global _storing_bytes
    _storing_bytes += len(body)

    async def run() -> None:
        name = await _put_answer_object(body)
        async with _storing_write_slot():
            finished = await finish(name, later=True)
        if name and not finished:
            # The claim was erased or closed during the upload: nothing names this object. Deleted
            # with the slot given back, so a slow delete holds up no other answer.
            await media.delete_objects(deque([name]))

    def done(task: asyncio.Task) -> None:
        global _storing_bytes
        _storing.discard(task)
        _storing_bytes -= len(body)

    context = contextvars.Context()
    task = asyncio.get_running_loop().create_task(run(), context=context)
    _storing.add(task)
    task.add_done_callback(done, context=context)


def _storing_write_slot() -> asyncio.Semaphore:
    """Bound to the running loop, as `archive._get_sem`."""
    global _storing_writes, _storing_writes_loop
    loop = asyncio.get_running_loop()
    if _storing_writes is None or _storing_writes_loop is not loop:
        _storing_writes, _storing_writes_loop = asyncio.Semaphore(MAX_STORING_WRITES), loop
    return _storing_writes


async def _put_answer_object(body: bytes) -> str | None:
    """The name of the new object holding `body`, or None when the store did not take it."""
    name = f"{ANSWER_OBJECT_PREFIX}/{uuid.uuid4().hex}/{hashlib.sha256(body).hexdigest()}"
    try:
        async with asyncio.timeout(_OBJECT_PUT_TIMEOUT_S):
            await media.store().put_named(name, body)
        return name
    except Exception as exc:  # noqa: BLE001 - the row carries the answer instead
        logging.getLogger("treg.idempotency").warning(
            "answer upload failed, kept in the row: %s", failure_reason(exc))
        return None


async def drain() -> None:
    """Wait for the answers still being stored."""
    while _storing:
        tasks = list(_storing)
        await asyncio.gather(*tasks, return_exceptions=True)
        # Not left to the done callback: a gather of finished tasks never yields to it.
        _storing.difference_update(tasks)


@dataclass(frozen=True)
class IdempotencyPruneResult:
    cutoff: datetime
    upper_id: int
    eligible: int
    deleted: int
    batches: int
    complete: bool
    page_timeouts: int = 0


_PAGE_TIMEOUT_S = 60
_DELETE_TIMEOUT_S = 15


async def prune_expired_idempotency(*, batch_size: int = 200, pause_s: float = 0.25,
                                   max_batches: int = 10000, dry_run: bool = False,
                                   make_session=session_maker) -> IdempotencyPruneResult:
    """Remove only completed, expired answers, with a fixed window and bounded transactions.

    Page IDs first, then filter the DELETE: filtering before LIMIT can walk the entire cold
    history to find one expired row. The primary-key cursor bounds each page without a migration.
    Concurrent caller cleanup is harmless: the DELETE repeats the eligibility predicate and skips a
    row someone else has locked. Such a row counts in `eligible`, not `deleted`; the next run takes
    it if it is still there.
    Pending claims and responses valid at the start of the sweep cannot be removed.

    **Timeout resilience.** After a large first prune (or any mass delete), dead tuple bloat can
    make even a bounded page SELECT slow: the executor must skip invisible rows to find N visible
    ones. The page SELECT uses a 60s timeout; if that expires, the cursor advances by batch_size
    (the page is skipped, not retried) and the sweep continues. The next cron run starts from the
    front, so skipped pages are retried on fresh autovacuum state. Any skipped page makes the
    result incomplete, even when later pages succeed; three consecutive timeouts stop traversal.

    Ops note: after a large initial prune, run `VACUUM (ANALYZE) idempotentcall` once. Autovacuum
    handles routine churn; manual vacuum is only needed after an abnormally large delete ratio.
    """
    if not 1 <= batch_size <= 1000 or not 1 <= max_batches <= 10000:
        raise ValueError("batch_size must be 1..1000 and max_batches must be 1..10000")
    if not 0 <= pause_s <= 60:
        raise ValueError("pause_s must be 0..60")
    log = logging.getLogger("treg.idempotency")

    async def bound_page(db):
        if db.bind.dialect.name == "postgresql":
            await db.execute(text("SET LOCAL lock_timeout = '1s'"))
            await db.execute(text(f"SET LOCAL statement_timeout = '{_PAGE_TIMEOUT_S}s'"))

    async def bound_delete(db):
        if db.bind.dialect.name == "postgresql":
            await db.execute(text("SET LOCAL lock_timeout = '1s'"))
            await db.execute(text(f"SET LOCAL statement_timeout = '{_DELETE_TIMEOUT_S}s'"))

    async with make_session() as db:
        await bound_page(db)
        cutoff = (await db.scalar(select(func.current_timestamp()))).replace(tzinfo=None)
        upper_id = (await db.scalar(select(func.max(IdempotentCall.id)))) or 0
        eligible_where = (
            IdempotentCall.status == "done",
            IdempotentCall.expires_at < cutoff,
            IdempotentCall.id <= upper_id,
        )
    cursor = eligible = deleted = batches = page_timeouts = 0
    consecutive_timeouts = 0
    complete = False
    while batches < max_batches:
        rows = None
        try:
            async with make_session() as db:
                await bound_page(db)
                rows = (await db.execute(select(
                    IdempotentCall.id, IdempotentCall.status, IdempotentCall.expires_at,
                ).where(
                    IdempotentCall.id <= upper_id, IdempotentCall.id > cursor,
                ).order_by(IdempotentCall.id).limit(batch_size))).all()
        except Exception as exc:
            is_timeout = "statement timeout" in str(exc).lower() or "QueryCanceledError" in type(exc).__name__
            if is_timeout:
                page_timeouts += 1
                consecutive_timeouts += 1
                log.warning(
                    "idempotency prune page timeout: cursor=%d batch_size=%d consecutive=%d (advancing)",
                    cursor, batch_size, consecutive_timeouts)
                cursor += batch_size
                batches += 1
                if cursor >= upper_id:
                    complete = True
                    break
                if consecutive_timeouts >= 3:
                    log.error("idempotency prune: %d consecutive page timeouts, stopping", consecutive_timeouts)
                    break
                await asyncio.sleep(pause_s)
                continue
            raise
        consecutive_timeouts = 0
        if not rows:
            complete = True
            break
        ids = [row.id for row in rows if row.status == "done" and row.expires_at < cutoff]
        eligible += len(ids)
        if ids and not dry_run:
            async with make_session() as db:
                await bound_delete(db)
                unlocked = select(IdempotentCall.id).where(
                    *eligible_where, IdempotentCall.id.in_(ids)).with_for_update(skip_locked=True)
                removed = (await db.execute(delete(IdempotentCall).where(
                    IdempotentCall.id.in_(unlocked),
                ).returning(IdempotentCall.id))).all()
                await db.commit()
                deleted += len(removed)
        cursor = rows[-1].id
        batches += 1
        complete = len(rows) < batch_size or cursor == upper_id
        if batches % 50 == 0:
            log.info(
                "idempotency prune: batches=%d deleted=%d cursor=%d timeouts=%d",
                batches, deleted, cursor, page_timeouts)
        if complete:
            break
        await asyncio.sleep(pause_s)

    return IdempotencyPruneResult(
        cutoff, upper_id, eligible, deleted, batches, complete and page_timeouts == 0, page_timeouts,
    )


@dataclass(frozen=True)
class IdempotencyTrimResult:
    cutoff: datetime
    upper_id: int
    examined: int
    trimmed: int
    bytes_freed: int
    batches: int
    complete: bool
    start_after: int = 0
    resume_after: int = 0
    stopped: str = ""


# One trim page can hold a thousand answers of up to `archive_max_body_bytes` each, so their number
# does not bound the worker's memory; their size does.
_TRIM_READ_BYTES = 16 * 1024 * 1024


async def _rows_matching_archive(db: AsyncSession, wanted: dict[int, str], left,
                                 ) -> tuple[list[tuple[int, int]], set[int]]:
    """`(id, size)` of each row in `wanted` (id -> archived sha256) whose own bytes have that hash,
    and the ids not read because `left()`, the seconds still allowed, ran out between groups.

    Sizes are read first (`length` of a stored value reads no body), then the bodies at most
    `_TRIM_READ_BYTES` at a time, or one at a time when a single answer is larger. Each group is
    dropped before the next is read."""
    sizes = (await db.execute(select(IdempotentCall.id, func.length(IdempotentCall.response_body)).where(
        IdempotentCall.id.in_(wanted), IdempotentCall.response_body.is_not(None),
    ).order_by(IdempotentCall.id))).all()
    groups: list[list[int]] = []
    room = 0
    for row_id, size in sizes:
        if not groups or size > room:
            groups.append([])
            room = _TRIM_READ_BYTES
        groups[-1].append(row_id)
        room -= size
    same: list[tuple[int, int]] = []
    for n, ids in enumerate(groups):
        if left() <= 0:
            return same, {i for group in groups[n:] for i in group}
        bodies = (await db.execute(select(IdempotentCall.id, IdempotentCall.response_body)
                                   .where(IdempotentCall.id.in_(ids)))).all()
        same += sorted((b.id, len(b.response_body)) for b in bodies
                       if b.response_body is not None and archive.content_hash(b.response_body) == wanted[b.id])
        del bodies
    return same, set()


# Seconds between tries of a page whose replica read was cancelled. Once one long query has used up
# the replica's standby delay, every other query is cancelled at once until replay catches up.
_CONFLICT_WAITS_S = (10, 30, 60)


async def trim_archived_answers(*, batch_size: int = 200, pause_s: float = 0.25,
                                max_batches: int = 10000, min_age_s: int = 600, dry_run: bool = False,
                                after: int = 0, max_seconds: float | None = None, on_progress=None,
                                make_session=session_maker, make_read_session=read_session_maker,
                                clock=time.monotonic) -> IdempotencyTrimResult:
    """Drop a live retry row's own copy of an answer the archive holds byte for byte.

    Without this the same answer is stored twice, once per table, for a day. A row qualifies when its call's `CallRecord`
    names an archive answer, that answer still carries its bytes (`archive.bytes_on_file`), and the
    sha256 of the row's own bytes equals it. Only then is `response_body` cleared and the archive
    entry named; a replay reads it from there (`_archived_answer`), and a 410 answers if it is gone.

    `min_age_s`: the archive records a moment after the call and can shed a recording under load,
    so a row is looked at only once it is ten minutes old. Paged like `prune_expired_idempotency`:
    a fixed upper id, id pages without bodies first, bodies read only for qualifying rows and at
    most `_TRIM_READ_BYTES` at a time.

    `after` starts the walk past an id an earlier pass already decided; `resume_after` is the last id
    up to which every row was decided here, so the next pass starts there instead of re-reading the
    whole live day. A row is left for the next pass while it is a live pending claim (neither expired
    nor stale: its owner renews it), younger than `min_age_s`, its archive key is held by someone
    else (`FOR SHARE SKIP LOCKED` skipped it), or the budget ran out before its update. A dead claim
    no prune removes is passed over, not deleted. `on_progress(resume_after)` runs after each
    committed page, outside its session, so a run that fails later keeps what it did, and once at
    the start when a stale `after` was reset. The walk stops at the first page whose rows were all
    claimed too recently (`stopped="young"`; the claim time is `expires_at` less the window, which
    a lease renewal never moves, unlike `created_at`), or once `max_seconds` have gone by, inside a
    page too (`stopped="budget"`). A row passed over while it had no archive link keeps its own copy
    until it expires; that costs space, never an answer.

    The two reads that find a row's archive answer (its `CallRecord` link and `archive.bytes_on_file`)
    go to `make_read_session`, the replica when one is configured: both are random reads over large
    tables, and both are checked again by the update itself (`archive.answer_on_file`, the row's
    own state), so a replica behind the primary only leaves a row for a later pass. A replica that
    cancels one of them to keep replaying, or closes the connection between two, gets the page again,
    still there and never on the primary, after each of `_CONFLICT_WAITS_S`, with no page session
    open meanwhile. Cancelled once more, or with too little budget left to wait, the walk ends before
    that page (`stopped="conflict"`); a connection still lost after every wait fails the run.
    """
    if not 1 <= batch_size <= 1000 or not 1 <= max_batches <= 10000:
        raise ValueError("batch_size must be 1..1000 and max_batches must be 1..10000")
    if after < 0 or (max_seconds is not None and not (math.isfinite(max_seconds) and max_seconds > 0)):
        raise ValueError("after must be >= 0 and max_seconds a finite positive number")
    log = logging.getLogger("treg.idempotency")

    async def bound(db):
        if db.bind.dialect.name == "postgresql":
            await db.execute(text("SET LOCAL lock_timeout = '1s'"))
            await db.execute(text(f"SET LOCAL statement_timeout = '{_PAGE_TIMEOUT_S}s'"))

    @asynccontextmanager
    async def reading(db):
        # With no replica the reader is the primary's own pool: reuse the page's session rather
        # than wait on a second connection a one-connection pool can never give.
        if make_read_session is make_session:
            yield db
            return
        async with make_read_session() as rdb:
            await bound(rdb)
            yield rdb

    started = clock()

    def left() -> float:
        return math.inf if max_seconds is None else max_seconds - (clock() - started)

    async with make_session() as db:
        await bound(db)
        cutoff = (await db.scalar(select(func.current_timestamp()))).replace(tzinfo=None)
        upper_id = (await db.scalar(select(func.max(IdempotentCall.id)))) or 0
    settled_before = cutoff - timedelta(seconds=min_age_s)
    claimed_before = settled_before + timedelta(seconds=IDEMPOTENCY_WINDOW_S)  # as an `expires_at`
    stale_before = cutoff - timedelta(seconds=IDEMPOTENCY_STALE_PENDING_S)
    if after > upper_id:  # a cursor from before the table was emptied or restored
        after = 0
        if on_progress is not None:
            await on_progress(0)
    cursor = resume_after = after
    decided = True
    examined = trimmed = freed = batches = 0
    complete = False
    stopped = "max_batches"
    conflicts = wait_s = 0
    while batches < max_batches:
        if wait_s:
            await asyncio.sleep(wait_s)   # here, so the page's own session is closed
            wait_s = 0
        if (batches or conflicts) and left() <= 0:
            stopped = "budget"
            break
        out_of_time = False
        async with make_session() as db:
            await bound(db)
            page = (await db.execute(select(
                IdempotentCall.id, IdempotentCall.org_id, IdempotentCall.call_ref, IdempotentCall.status,
                IdempotentCall.response_status, IdempotentCall.created_at, IdempotentCall.expires_at,
                IdempotentCall.archive_content_hash, IdempotentCall.response_body.is_not(None).label("has_body"),
            ).where(IdempotentCall.id > cursor, IdempotentCall.id <= upper_id)
              .order_by(IdempotentCall.id).limit(batch_size))).all()
            if not page:
                complete, stopped = True, "end"
                break
            if all(r.expires_at >= claimed_before for r in page):
                complete, stopped = True, "young"
                break
            undecided = {r.id for r in page
                         if (r.status == "pending" and r.expires_at >= cutoff and r.created_at >= stale_before)
                         or (r.status != "pending" and r.created_at >= settled_before)}
            rows = [r for r in page if r.status == "done" and r.has_body and r.call_ref
                    and r.archive_content_hash is None and 200 <= (r.response_status or 0) < 300
                    and r.created_at < settled_before and r.expires_at >= cutoff]
            wanted = {}
            if rows:
                try:
                    async with reading(db) as rdb:
                        links = {(c.org_id, c.call_ref): (c.archive_key_hash, c.archive_content_hash)
                                 for c in (await rdb.execute(select(
                                     CallRecord.org_id, CallRecord.call_ref, CallRecord.archive_key_hash,
                                     CallRecord.archive_content_hash,
                                 ).where(CallRecord.call_ref.in_({r.call_ref for r in rows}),
                                         CallRecord.archive_content_hash.is_not(None),
                                         CallRecord.request_text.is_(None)))).all()}
                        wanted = {r.id: links[(r.org_id, r.call_ref)] for r in rows
                                  if (r.org_id, r.call_ref) in links}
                        on_file = await archive.bytes_on_file(rdb, set(wanted.values()))
                except Exception as exc:
                    # A replica cancels the statement in its way, or closes a session between two.
                    lost = make_read_session is not make_session and is_connection_lost(exc)
                    if not lost and not is_recovery_conflict(exc):
                        raise
                    # Nothing on this page was written. Leave the saved place as it is, and never retry
                    # the read on the primary: that is the load the replica is there to take.
                    if conflicts < len(_CONFLICT_WAITS_S) and left() > _CONFLICT_WAITS_S[conflicts]:
                        wait_s = _CONFLICT_WAITS_S[conflicts]
                        conflicts += 1
                        log.info("idempotency trim: the replica %s, trying again in %ds: cursor=%d",
                                 "closed the connection" if lost else "cancelled a read", wait_s, cursor)
                        continue
                    if lost and conflicts >= len(_CONFLICT_WAITS_S):
                        raise       # still gone after every wait: a replica that is down, not busy
                    log.warning("idempotency trim: the replica %s, stopping: cursor=%d",
                                "closed the connection" if lost else "cancelled a read", cursor)
                    stopped = "conflict"
                    break
                wanted = {i: pair for i, pair in wanted.items() if pair in on_file}
            conflicts = 0
            examined += len(rows)
            if wanted:
                same, unread = await _rows_matching_archive(
                    db, {i: pair[1] for i, pair in wanted.items()}, left)
                if unread:
                    undecided |= unread
                    out_of_time = True
                if same and not dry_run:
                    # Hold the keys only for the updates below, after the bodies are read and
                    # hashed, so row retention cannot delete an answer between the check above and
                    # the trim, and a recorder (which locks the key) waits for the updates only. A
                    # key someone else holds is left for the next trim.
                    held = await archive.lock_keys_for_share(db, {wanted[i][0] for i, _ in same})
                    undecided |= {i for i, _ in same if wanted[i][0] not in held}
                    same = [(i, size) for i, size in same if wanted[i][0] in held]
                for n, (row_id, size) in enumerate(same):
                    if left() <= 0:
                        undecided |= {i for i, _ in same[n:]}
                        out_of_time = True
                        break
                    if dry_run:
                        trimmed, freed = trimmed + 1, freed + size
                        continue
                    key_hash, body_hash = wanted[row_id]
                    # The 2xx is checked again: an erasure since the page was read left a 410 body
                    # here, and replacing it with the archive pointer would replay the erased answer.
                    done = (await db.execute(update(IdempotentCall).where(
                        IdempotentCall.id == row_id, IdempotentCall.status == "done",
                        IdempotentCall.response_status >= 200, IdempotentCall.response_status < 300,
                        IdempotentCall.response_body.is_not(None), IdempotentCall.archive_content_hash.is_(None),
                        archive.answer_on_file(on_file[key_hash, body_hash], key_hash, body_hash),
                    ).values(response_body=None, archive_key_hash=key_hash, archive_content_hash=body_hash)
                    .execution_options(synchronize_session=False))).rowcount
                    trimmed, freed = trimmed + done, freed + (size if done else 0)
                await db.commit()
        before = resume_after
        if decided:
            first = min(undecided, default=None)
            for r in page:
                if first is not None and r.id >= first:
                    decided = False
                    break
                resume_after = r.id
        if on_progress is not None and resume_after != before:
            await on_progress(resume_after)
        if out_of_time:
            batches += 1  # the page committed what it did before the budget ran out
            stopped = "budget"
            break
        cursor = page[-1].id
        batches += 1
        if len(page) < batch_size or cursor >= upper_id:
            complete, stopped = True, "end"
            break
        if batches % 50 == 0:
            log.info("idempotency trim: batches=%d trimmed=%d freed=%d cursor=%d", batches, trimmed, freed, cursor)
        await asyncio.sleep(max(0.0, min(pause_s, left())))
    return IdempotencyTrimResult(cutoff, upper_id, examined, trimmed, freed, batches, complete,
                                 after, resume_after, stopped)


ERASED_REPLAY_DETAIL = {
    "error": "erased",
    "message": "This call's stored answer was erased on request. Send a new Idempotency-Key to call again.",
}


async def replaying_from(db: AsyncSession, org_id: int, key_hashes: list[str],
                         besides: list[str]) -> list[str]:
    """The team's calls, other than `besides`, whose retry answer is only in the archive under one
    of `key_hashes` (the trim dropped their own copy) -> call refs. Deleting the key loses it."""
    if not key_hashes:
        return []
    refs = (await db.execute(select(IdempotentCall.call_ref).where(
        IdempotentCall.archive_key_hash.in_(key_hashes), IdempotentCall.archive_content_hash.is_not(None),
        IdempotentCall.org_id == org_id, IdempotentCall.status == "done",
        IdempotentCall.expires_at > utcnow_naive()))).scalars().all()
    return sorted(set(refs) - set(besides))


async def erase_replays(db: AsyncSession, org_id: int, call_refs: list[str]) -> tuple[int, deque[str]]:
    """An erasure request (application/call_data_erasure.py), in `db` (no commit) -> rows changed,
    and the answers' objects for the caller to delete once it has committed.

    A claim of the team's on one of `call_refs` keeps its money and its key, but its
    stored answer and archive pointer go and a retry gets a 410 saying so, the shape an abandoned
    claim gets: never an empty success, and never the archived answer the erasure removed."""
    if not call_refs:
        return 0, deque()
    body = json.dumps({"detail": ERASED_REPLAY_DETAIL}, separators=(",", ":")).encode()
    named = (IdempotentCall.org_id == org_id, IdempotentCall.call_ref.in_(call_refs))
    # Every claim is locked, not only those with an object: one still being stored gets its name
    # between this read and the update otherwise. A pending one is closed here, so its answer, when
    # the upload ends, finds no claim to finish and deletes its object.
    objects = deque(name for name in (await db.execute(
        select(IdempotentCall.response_object).where(*named).with_for_update())).scalars() if name)
    result = await db.execute(update(IdempotentCall).where(*named).values(
        status="done", response_status=410, response_body=body, response_media_type="application/json",
        archive_key_hash=None, archive_content_hash=None, response_object=None
    ).execution_options(synchronize_session=False))
    return int(result.rowcount or 0), objects
