"""Host a reference file for a vendor or keep a private, short-lived copy of a call answer.

AIGC endpoints (reAPI, PiAPI, OpenRouter video) take reference images, voice clips and videos as
public URLs their fetcher downloads. An agent on a laptop has no host, and every paste host we tried
failed a vendor probe at least once (catbox unreachable from fal, tmpfiles answering HTML, uguu
timing out). This keeps the bytes in treg and serves them from an opaque token.

Deliberately not metered: hosting is a courtesy like polling, so money's entries stay untouched.
Bounded instead: a size cap per file, a daily byte quota per org, a TTL, and a media-only type list.

Bytes go to the archive's bucket under a random `hosted-media/v1/<hex>` key when `media_body_write`
is "r2", else into the row. No database connection is held while the bucket is read or written
(AGENTS.md rule 3): each database step opens and closes its own session around the storage I/O.
"""
import asyncio
import base64
import hmac
import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from itertools import batched
import logging
import secrets

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from ..config import get_settings
from ..domain.identity import session
from ..infra import object_store
from ..infra.db import session_maker
from ..models import CallRecordRemoval, Media, Org, _now

log = logging.getLogger("treg.media")

MAX_BYTES = 30 * 1024 * 1024          # matches the vendors' per-reference limits
DAILY_ORG_BYTES = 300 * 1024 * 1024   # ten maximal files a day; a runaway agent stops there
TTL = timedelta(days=7)               # reAPI's own output URLs live about this long
ALLOWED_PREFIXES = ("image/", "audio/", "video/")
# SVG is an image type that carries script. Served inline on the treg.to origin it would run with a
# logged-in viewer's session, and no vendor takes an SVG reference anyway.
DENIED_TYPES = frozenset({"image/svg+xml", "image/svg"})

# Vendors (PiAPI Seedance among them) validate reference URLs by the path extension, not by
# Content-Type. Tokens are urlsafe (no dots), so an optional ".ext" suffix on the public URL is
# decorative for lookup and required for those probes. Map only the types we host; unknown types
# keep an extensionless URL rather than guess wrong.
_EXTENSION_FOR_TYPE = {
    "application/json": ".json",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/x-icon": ".ico",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
}


def extension_for(content_type: str) -> str:
    """Suffix for a hosted URL (".mp4"), or "" when the type has no known extension."""
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    return _EXTENSION_FOR_TYPE.get(ctype, "")


def token_from_path(raw: str) -> str:
    """Strip an optional ".ext" suffix. Tokens never contain dots (token_urlsafe)."""
    return raw.split(".", 1)[0]


KEY_PREFIX = "hosted-media/v1/"
ANSWER_KEY_PREFIX = "hosted-media/call-v1/"
ANSWER_MAX_BYTES = 64 * 1024 * 1024
_ANSWER_PREFIX = "a~"  # ~ is outside the urlsafe base64 alphabet of hosted files
_UPLOAD_LIMIT = 4
_uploads: dict[str, asyncio.Task[Media | None]] = {}

SWEEP_BATCH = 100        # expired rows removed per upload; each upload adds one
DELETE_QUEUE_MAX = 1000  # swept objects waiting for the background deleter
DELETE_RUN_S = 60.0      # one deleter run's budget
_QUOTA_LOCK = 0x6D656469  # pg_advisory_xact_lock namespace: "medi"
_ANSWER_LOCK = 0x616E7377  # "answ"

_delete_queue: deque[str] = deque()
_deleter: asyncio.Task | None = None

_store_override: object_store.StreamedObjectStore | None = None
_store_cache: tuple[tuple, object_store.StreamedObjectStore | None] | None = None


class MediaRejected(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code, self.detail = status_code, detail
        super().__init__(detail)


class MediaUnavailable(Exception):
    """The object store could not serve a body that should be there."""


def use_store(store: object_store.StreamedObjectStore | None) -> None:
    """Tests and local tools: serve every call from `store` (None restores the configured one)."""
    global _store_override
    _store_override = store


def store() -> object_store.StreamedObjectStore | None:
    """The bucket bodies are read from and written to, or None while it is not configured. Opened
    whenever it is configured, whatever `media_body_write` says, so rows written before a switch
    back to "db" are still served."""
    global _store_cache
    if _store_override is not None:
        return _store_override
    s = get_settings()
    sig = (s.archive_object_store_endpoint, s.archive_object_store_bucket,
           s.archive_object_store_access_key_id, s.media_r2_timeout_s)
    if _store_cache is None or _store_cache[0] != sig:
        opened = (object_store.build_r2(s, max_body_bytes=ANSWER_MAX_BYTES, timeout_s=s.media_r2_timeout_s)
                  if object_store.configured(s) else None)
        _store_cache = (sig, opened)
    return _store_cache[1]


def validate_configuration() -> None:
    """Startup check: writing bodies to a bucket that is not configured fails loud, not per upload."""
    if get_settings().media_body_write == "r2" and store() is None:
        raise RuntimeError("media_body_write is r2 but the archive object store is not configured")


async def put(*, org_id: int, body: bytes, content_type: str) -> Media:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if not ctype.startswith(ALLOWED_PREFIXES) or ctype in DENIED_TYPES:
        raise MediaRejected(415, f"only image/*, audio/* and video/* (not SVG) can be hosted, not {ctype or 'an untyped body'!r}")
    if not body:
        raise MediaRejected(400, "empty body")
    if len(body) > MAX_BYTES:
        raise MediaRejected(413, f"file is {len(body)} bytes; the cap is {MAX_BYTES}")
    to_store = get_settings().media_body_write == "r2"
    st = store() if to_store else None
    if to_store and st is None:
        raise MediaRejected(503, "media storage is not configured")
    now = _now()
    swept = await _sweep(now)
    queue_deletes(swept if to_store else [key for key in swept if key.startswith(ANSWER_KEY_PREFIX)])
    key = KEY_PREFIX + secrets.token_hex(32) if to_store else None
    row = Media(token=secrets.token_urlsafe(24), org_id=org_id, content_type=ctype, size=len(body),
                body=None if key else body, object_key=key, created_at=now, expires_at=now + TTL)
    async with session_maker() as db:
        if db.get_bind().dialect.name == "postgresql":
            # One upload per team at a time between the insert and the quota sum, so concurrent
            # uploads cannot all pass the check. SQLite serializes the insert's write lock instead.
            await db.execute(select(func.pg_advisory_xact_lock(_QUOTA_LOCK, org_id)))
        db.add(row)
        await db.flush()
        used = (await db.execute(select(func.coalesce(func.sum(Media.size), 0)).where(
            Media.org_id == org_id, ~Media.token.startswith(_ANSWER_PREFIX),
            Media.created_at >= now - timedelta(days=1)))).scalar_one()
        if used > DAILY_ORG_BYTES:
            await db.rollback()
            raise MediaRejected(429, f"this team has hosted {used - len(body)} bytes in the last 24 h; "
                                     f"the daily quota is {DAILY_ORG_BYTES}")
        await db.commit()
    if key is None:
        return row  # every field the router answers with was set above; no re-read of the body
    # The row exists before its object does, but its token is returned only after the PUT: no URL
    # can reach the row in between. A failed PUT removes the row and leaves any partial object to
    # the bucket's lifecycle rule.
    try:
        await st.put_named(key, body)
    except BaseException as exc:
        async with session_maker() as db:
            # By token too: SQLite may reuse the id if the team was deleted during the PUT.
            await db.execute(delete(Media).where(Media.id == row.id, Media.token == row.token))
            await db.commit()
        if isinstance(exc, object_store.ObjectStoreError):
            log.warning("media upload failed reason=%s", exc.reason)
            raise MediaRejected(503, "media storage is unavailable; try again") from None
        raise
    return row


async def _sweep(now) -> list[str]:
    """Delete one bounded batch of expired rows in its own transaction; returns their object keys."""
    async with session_maker() as db:
        expired = (select(Media.id).where(Media.expires_at < now).order_by(Media.expires_at)
                   .limit(SWEEP_BATCH).with_for_update(skip_locked=True).cte("expired_media")
                   .prefix_with("MATERIALIZED", dialect="postgresql"))
        swept = (await db.execute(delete(Media).where(Media.id.in_(select(expired.c.id)))
                                  .returning(Media.object_key)
                                  .execution_options(synchronize_session=False))).scalars().all()
        await db.commit()
    return [key for key in swept if key]


def queue_deletes(keys: list[str]) -> None:
    """Hand swept objects to one background deleter, off the request path. Bounded by queue length
    and by time per run; what does not fit is left to the bucket's lifecycle rule on KEY_PREFIX."""
    global _deleter
    room = DELETE_QUEUE_MAX - len(_delete_queue)
    _delete_queue.extend(keys[:max(room, 0)])
    if not _delete_queue or (_deleter is not None and not _deleter.done()):
        return
    _deleter = asyncio.get_running_loop().create_task(delete_objects(_delete_queue))


async def delete_objects(keys: deque[str]) -> None:
    """Run after the rows commit. An erasure worker may exit as soon as its job returns."""
    if not keys:
        return
    st = store()
    try:
        async with asyncio.timeout(DELETE_RUN_S):
            while keys and st is not None:
                key = keys.popleft()
                try:
                    await st.delete_named(key)
                except object_store.ObjectStoreError as exc:
                    log.warning("media object delete failed reason=%s", exc.reason)
    except TimeoutError:
        log.warning("media object deletes left to the lifecycle rule count=%d", len(keys))
    keys.clear()


async def drain() -> None:
    """Wait for answer uploads and the deletes they queued."""
    if _uploads:
        await asyncio.gather(*list(_uploads.values()), return_exceptions=True)
    if _deleter is not None and not _deleter.done():
        await asyncio.gather(_deleter, return_exceptions=True)


def _answer_name(call_id: str) -> str:
    # Escape literal hyphens too, so "a:b", "a-b" and an indexed copy never alias.
    safe = re.sub(r"[^a-zA-Z0-9:]", lambda m: "~" + m[0].encode().hex(), call_id)
    return _ANSWER_PREFIX + safe.replace(":", "-") + "~~"


def answer_token(call_id: str, index: int | None = None) -> str:
    name = _answer_name(call_id) + (f"-f{index}" if index is not None else "")
    mac = hmac.digest(session.derived_key("call-answer-link"), name.encode(), "sha256")[:24]
    return name + "_" + base64.urlsafe_b64encode(mac).decode()


def is_answer_copy(row: Media) -> bool:
    return row.token.startswith(_ANSWER_PREFIX) or (row.object_key or "").startswith(ANSWER_KEY_PREFIX)


def answer_reference(token: str) -> tuple[str, int] | None:
    """Read a stored copy's call reference and file number without its bearer suffix."""
    match = re.match(r"^a~([0-9a-f]{32})(?:-r([0-9]+))?~~(?:-f([0-9]))?_", token)
    if not match:
        return None
    ref, attempt, index = match.groups()
    return (f"{ref}:r{attempt}" if attempt else ref, int(index) if index else -1)


def answer_url(row: Media) -> str:
    return f"{get_settings().public_url.rstrip('/')}/m/{row.token}{extension_for(row.content_type)}"


async def get(token: str, *, org_id: int | None = None, metadata_only: bool = False) -> Media | None:
    query = select(Media).where(Media.token == token, Media.expires_at > _now())
    if metadata_only:
        query = query.options(defer(Media.body))
    if org_id is not None:
        query = query.where(Media.org_id == org_id)
    if token.startswith(_ANSWER_PREFIX):
        query = query.join(Org, Org.id == Media.org_id).where(Org.archive_opt_out_at.is_(None))
    async with session_maker() as db:
        return await db.scalar(query)


async def find_answer(call_id: str, *, org_id: int | None = None, index: int | None = None) -> Media | None:
    token = answer_token(call_id, index)
    if pending := _uploads.get(token):
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            if not pending.cancelled() or asyncio.current_task().cancelling():
                raise
    return await get(token, org_id=org_id)


async def stored_answers(db, org_id: int, refs: list[str]) -> set[str]:
    """Check one page of already authorized calls without loading their bodies."""
    tokens = {answer_token(ref): ref for ref in refs}
    if not tokens:
        return set()
    query = select(Media.token).where(
        Media.org_id == org_id, Media.token.in_(tokens.keys()), Media.expires_at > _now())
    if db is None:
        async with session_maker() as session:
            found = await session.scalars(query)
            return {tokens[token] for token in found}
    found = await db.scalars(query)
    return {tokens[token] for token in found}


async def _chunks(body: bytes | AsyncIterator[bytes], size: int):
    if isinstance(body, bytes):
        if len(body) != size:
            raise MediaUnavailable("size_mismatch")
        for start in range(0, size, 1024 * 1024):
            yield body[start:start + 1024 * 1024]
        return
    total = 0
    async for chunk in body:
        total += len(chunk)
        if total > size:
            raise MediaUnavailable("size_mismatch")
        yield chunk
    if total != size:
        raise MediaUnavailable("size_mismatch")


async def keep_answer(*, org_id: int, call_id: str, content_type: str, size: int,
                      body: bytes | AsyncIterator[bytes], ttl_s: int,
                      index: int | None = None) -> Media | None:
    """Publish only a complete upload. A duplicate writer owns only its own random key."""
    if ttl_s <= 0 or not 0 < size <= ANSWER_MAX_BYTES:
        return None
    token = answer_token(call_id, index)
    st = store()
    if st is None and get_settings().media_body_write == "r2":
        raise MediaUnavailable("media storage is not configured")
    key = ANSWER_KEY_PREFIX + secrets.token_hex(32) if st else None
    now = _now()
    chunks = _chunks(body, size)
    published = False
    try:
        if st:
            await st.put_named_stream(key, chunks, size)
            data = None
        else:
            data = b"".join([part async for part in chunks])
        queue_deletes(await _sweep(now))
        row = Media(token=token, org_id=org_id, size=size, body=data, object_key=key,
                    content_type=content_type.partition(";")[0].strip().lower(),
                    created_at=now, expires_at=now + timedelta(seconds=ttl_s))
        async with session_maker() as db:
            if db.get_bind().dialect.name == "postgresql":
                await db.execute(select(func.pg_advisory_xact_lock_shared(_ANSWER_LOCK, org_id)))
            if not await db.scalar(select(Org.id).where(
                    Org.id == org_id, Org.archive_opt_out_at.is_(None)).with_for_update(read=True)):
                return None
            db.add(row)
            try:
                await db.flush()  # SQLite serializes writers from here through the removal check.
                if await db.scalar(select(CallRecordRemoval.id).where(
                        CallRecordRemoval.org_id == org_id, CallRecordRemoval.call_ref == call_id).limit(1)):
                    await db.rollback()
                    return None
                await db.commit()
            except IntegrityError:
                await db.rollback()
                existing = await db.scalar(select(Media).where(Media.token == token, Media.org_id == org_id))
                if existing is None:
                    raise
                return existing
            published = True
        return row
    finally:
        if key and not published:
            queue_deletes([key])


def start_answer_copy(*, org_id: int, call_id: str, content_type: str, size: int,
                      body: bytes | AsyncIterator[bytes] | None = None, ttl_s: int,
                      index: int | None = None, release: Callable[[], None] | None = None,
                      open_body: Callable[[], Awaitable[tuple[int, AsyncIterator[bytes],
                                                              Callable[[], None] | None]]] | None = None,
                      ) -> asyncio.Task[Media | None] | None:
    """Never queue unbounded live bodies behind slow storage or block the relay."""
    token = answer_token(call_id, index)
    if token in _uploads or len(_uploads) >= _UPLOAD_LIMIT:
        if release:
            release()
        return _uploads.get(token)

    async def upload():
        extra_release = None
        try:
            if open_body is not None:
                upload_size, upload_body, extra_release = await open_body()
            else:
                upload_size, upload_body = size, body
            return await keep_answer(org_id=org_id, call_id=call_id, content_type=content_type,
                                     size=upload_size, body=upload_body, ttl_s=ttl_s, index=index)
        except Exception as exc:  # noqa: BLE001 - best effort, never fail the paid call
            log.warning("answer copy failed reason=%s status=%s size=%s", object_store.failure_reason(exc),
                        getattr(exc, "status", None), size)
            return None
        finally:
            if extra_release:
                extra_release()

    def done(task):
        _uploads.pop(token, None)
        if release:
            release()  # also when cancelled before the coroutine's first instruction

    task = asyncio.create_task(upload())
    _uploads[token] = task
    task.add_done_callback(done)
    return task


async def delete_answer_rows(db, org_id: int | None, call_ids: list[str] | None = None) -> deque[str]:
    query = delete(Media).where(Media.token.startswith(_ANSWER_PREFIX))
    if org_id is not None:
        query = query.where(Media.org_id == org_id)
    if call_ids == []:
        return deque()
    if org_id is not None and db.get_bind().dialect.name == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(_ANSWER_LOCK, org_id)))
    query = query.returning(Media.object_key).execution_options(synchronize_session=False)
    if call_ids is None:
        return deque(key for key in await db.scalars(query) if key)
    keys = deque()
    for batch in batched(call_ids, 200):
        subset = query.where(or_(*(Media.token.startswith(_answer_name(ref)) for ref in batch)))
        keys.extend(key for key in await db.scalars(subset) if key)
    return keys


async def delete_answers_for_call(call_id: str, org_id: int | None = None) -> None:
    async with session_maker() as db:
        keys = await delete_answer_rows(db, org_id, [call_id])
        await db.commit()
    await delete_objects(keys)


async def delete_answers_for_org(org_id: int, *, session_factory=session_maker) -> None:
    async with session_factory() as db:
        keys = await delete_answer_rows(db, org_id)
        await db.commit()
    await delete_objects(keys)


async def open_body(row: Media, start: int = 0, end: int | None = None) -> AsyncIterator[bytes] | None:
    """Open [start, end) with no session held. A missing object is no longer on file."""
    if row.object_key is None:
        if row.body is None:
            return None

        async def inline():
            yield row.body[start:end]
        return inline()
    st = store()
    if st is None:
        raise MediaUnavailable("media storage is not configured")
    try:
        if end is not None or is_answer_copy(row):
            opened = await st.open_named_range(row.object_key, start, end if end is not None else row.size)
        else:
            opened = await st.open_named(row.object_key)
    except object_store.ObjectStoreError as exc:
        log.warning("media read failed reason=%s", exc.reason)
        raise MediaUnavailable(exc.reason) from None
    if opened is None:
        return None
    size, chunks = opened
    if size != row.size:
        await chunks.aclose()
        log.warning("media read failed reason=size_mismatch")
        raise MediaUnavailable("size_mismatch")
    return chunks
