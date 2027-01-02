"""Segment lookup tables on each worker: loaded in the background, read in memory.

The admin publishes one table per key kind (`domain/catalog/routing/segment_lookup.py`) to the
Redis database route rules live in (`TREG_KV_URL`): the body, base64 of the table bytes, under
`treg:segment-lookup:v1:<kind>:table:<sha256 of the bytes>`, then a small JSON pointer
`treg:segment-lookup:v1:<kind>:meta` naming that digest. Each worker reads every kind's pointer
every `segment_lookup_refresh_s` on a connection of its own (outside the shared pool, so a large
read never holds a pooled connection), downloads a body only when its digest moves, checks digest
and format, and swaps the table in whole. The pointer is the only truth: a worker follows whatever
digest it names, and a successful read that finds no pointer drops the table (a withdrawal).
Every failed read keeps the last table.

`lookup` never reads Redis: before a kind's first load lands it returns None, so `segment` records
none of its fields rather than `unknown` for every call, and the call keeps its default order.
With the switch off nothing here runs.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re

from ...config import get_settings
from ...domain.catalog.routing import segment_lookup as T

log = logging.getLogger("treg.segment_lookup")
META_KEY = "treg:segment-lookup:v1:{}:meta"
TABLE_KEY = "treg:segment-lookup:v1:{}:table:{}"
_META_TIMEOUT_S = 2.0
_TABLE_TIMEOUT_S = 60.0
_SHA = re.compile(r"[0-9a-f]{64}")


def _client():
    import redis.asyncio as redis

    return redis.Redis.from_url(get_settings().kv_url, decode_responses=True,
                                socket_connect_timeout=_META_TIMEOUT_S, socket_timeout=_TABLE_TIMEOUT_S)


async def _body(client, kind: str, sha: str) -> bytes:
    async with asyncio.timeout(_TABLE_TIMEOUT_S):
        text = await client.get(TABLE_KEY.format(kind, sha))
    if text is None or len(text) > get_settings().segment_lookup_max_bytes * 4 // 3 + 4:
        raise ValueError("table missing or too large")
    body = base64.b64decode(text, validate=True)
    if hashlib.sha256(body).hexdigest() != sha:
        raise ValueError("table is not the one named")
    return body


class Reader:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.table: T.Table | None = None
        self.sha: str | None = None
        self.version = 0

    async def refresh(self) -> None:
        client = None
        try:
            client = _client()
            async with asyncio.timeout(_META_TIMEOUT_S):
                raw = await client.get(META_KEY.format(self.kind))
            if raw is None:
                # A read that succeeds with no pointer is a withdrawal (or nothing published
                # yet): drop the table so calls keep the default order, and accept whatever
                # version is published next. A failed read never gets here.
                if self.table is not None:
                    log.info("segment lookup %s withdrawn", self.kind)
                self.table, self.sha, self.version = None, None, 0
                return
            meta = json.loads(raw)
            sha, version = meta["sha256"], int(meta["version"])
            if not isinstance(sha, str) or not _SHA.fullmatch(sha):
                raise ValueError("invalid meta")
            if sha == self.sha:
                return
            body = await _body(client, self.kind, sha)
            table = await asyncio.to_thread(T.decode, body)
            if table.kind != self.kind:
                raise ValueError("table of another key kind")
        except asyncio.CancelledError:
            raise
        except (Exception, binascii.Error) as exc:  # noqa: BLE001 - routing keeps the last table, or none
            log.warning("segment lookup %s not loaded: %s", self.kind, type(exc).__name__)
            return
        finally:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001 - a closed socket is the goal
                    pass
        self.table, self.sha, self.version = table, sha, version
        log.info("segment lookup %s loaded: version %d, %d rows", self.kind, version, len(table))


_readers = {kind: Reader(kind) for kind in T.KINDS}


def enabled() -> bool:
    return get_settings().segment_lookup_enabled


def loaded(kind: str) -> bool:
    return enabled() and _readers[kind].table is not None


def lookup(kind: str, keyed_hex: str) -> dict[str, str] | None:
    """The fields of `kind`'s table for a call-event key; None when off or not loaded yet."""
    table = _readers[kind].table if enabled() else None
    return table.lookup(keyed_hex) if table is not None else None


async def published(kind: str) -> str | None:
    """The digest of the table that is published now, "" when none is; None when the store cannot be read."""
    if not enabled():
        return ""
    client = _client()
    try:
        async with asyncio.timeout(_META_TIMEOUT_S):
            raw = await client.get(META_KEY.format(kind))
        sha = json.loads(raw)["sha256"] if raw else ""
        return sha if not sha or _SHA.fullmatch(sha) else None
    except Exception as exc:  # noqa: BLE001 - whoever asks goes on with what it has
        log.warning("segment lookup %s pointer not read: %s", kind, type(exc).__name__)
        return None
    finally:
        await client.aclose()


async def published_body(kind: str, sha: str) -> bytes | None:
    """The bytes of a published table, or None when the store has no such table."""
    if not enabled() or not _SHA.fullmatch(sha):
        return None
    client = _client()
    try:
        return await _body(client, kind, sha)
    except ValueError:
        return None
    finally:
        await client.aclose()


async def _refresh_all() -> None:
    for reader in _readers.values():
        await reader.refresh()


async def warm() -> None:
    """One load of every kind before a worker serves; a failure is logged and left to `keep_fresh`."""
    if enabled():
        await _refresh_all()


async def keep_fresh() -> None:
    while True:
        await asyncio.sleep(get_settings().segment_lookup_refresh_s)
        await _refresh_all()


def reset(*tables: T.Table) -> None:
    """Fresh readers (tests), holding the given tables."""
    global _readers
    _readers = {kind: Reader(kind) for kind in T.KINDS}
    for table in tables:
        _readers[table.kind].table = table
