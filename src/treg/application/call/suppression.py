"""People suppression on the call path: the list held in memory, and the two checks.

Each worker keeps the suppressed digests in memory and reloads them in the background every
`suppression_refresh_s`, so a call never reads the database for them and holds no connection for
them. A worker reads the list once before it serves; a failed reload keeps the last list. A worker
that has never loaded it refuses people endpoints until it has (fail closed), and so does one with
the feature on but no key. Every other endpoint is untouched.
"""
from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import unquote

from sqlalchemy import select

from ...config import get_settings
from ...domain import suppression as rules
from ...domain.catalog import store as catalog_store
from ...infra.db import session_maker
from ...models import PeopleSuppression
from .evidence import _decompress_for_scan
from .types import CallFailure

READ_TIMEOUT_S = 2.0
_clock = time.monotonic
log = logging.getLogger("treg.suppression")

OPTED_OUT = {
    "error": "opted_out",
    "message": ("This person asked treg not to return their contact details. "
                "Nothing was sent to a provider for this answer and you were not charged."),
}
UNSCANNABLE = {
    "error": "suppression_unavailable",
    "message": "treg could not read this answer to check its opt-out list; not charged.",
}
UNAVAILABLE = {
    "error": "suppression_unavailable",
    "message": "treg cannot check its opt-out list right now; not charged, try again shortly.",
}


class _List:
    def __init__(self) -> None:
        self.digests: frozenset[tuple[str, str]] = frozenset()
        self.loaded = False
        self.next_refresh = 0.0
        self.task: asyncio.Task | None = None

    async def refresh(self) -> None:
        try:
            async with asyncio.timeout(READ_TIMEOUT_S), session_maker() as db:
                rows = (await db.execute(select(PeopleSuppression.kind, PeopleSuppression.digest))).all()
        except Exception:  # a failed or timed-out read keeps the last list
            log.warning("suppression list refresh failed", exc_info=True)
            return
        self.digests = frozenset((kind, digest) for kind, digest in rows)
        self.loaded = True

    def current(self) -> tuple[bool, frozenset[tuple[str, str]]]:
        """(loaded, digests), at once; a stale list starts one background reload."""
        if _clock() >= self.next_refresh and (self.task is None or self.task.done()):
            self.next_refresh = _clock() + get_settings().suppression_refresh_s
            try:
                self.task = asyncio.get_running_loop().create_task(self.refresh())
            except RuntimeError:  # no running loop: keep the list we have
                pass
        return self.loaded, self.digests


_list = _List()


def enabled() -> bool:
    return get_settings().suppression_enabled


def key() -> bytes | None:
    k = get_settings().suppression_key
    return k.encode() if k else None


async def warm() -> None:
    """Read the list once before a worker serves. A failure is logged; calls then fail closed on
    people endpoints until a reload lands."""
    if not enabled():
        return
    if key() is None:
        log.error("TREG_SUPPRESSION_ENABLED without TREG_SUPPRESSION_KEY: people endpoints refuse")
    _list.next_refresh = _clock() + get_settings().suppression_refresh_s
    await _list.refresh()


def reset() -> None:
    global _list
    if _list.task is not None and not _list.task.done():
        try:
            _list.task.cancel()
        except RuntimeError:  # its loop already closed (between isolated tests)
            pass
    _list = _List()


def _state(endpoint: dict | None) -> tuple[bytes, frozenset[tuple[str, str]]] | None:
    """The key and digests to check this endpoint against, None when nothing is to be checked.
    Raises when the endpoint must be checked but cannot be."""
    if not enabled() or endpoint is None or not rules.applies(endpoint):
        return None
    loaded, digests = _list.current()
    k = key()
    if k is None or not loaded:
        raise CallFailure("suppression_unavailable", status_code=503, detail=UNAVAILABLE,
                          retry_after_s=5)
    return (k, digests) if digests else None


def _decode(data: bytes | str) -> str:
    return data if isinstance(data, str) else data.decode("utf-8", errors="replace")


_FIELDS: dict[str, frozenset[str]] = {}


def _linkedin_fields(endpoint: dict | None) -> frozenset[str]:
    """The endpoint's LinkedIn input fields, worked out once per endpoint per worker."""
    if not endpoint or not endpoint.get("id"):
        return frozenset()
    if (names := _FIELDS.get(endpoint["id"])) is None:
        names = _FIELDS[endpoint["id"]] = rules.linkedin_fields(endpoint)
    return names


def check_request(endpoint: dict | None, *parts: bytes | str, path: str = "") -> None:
    """Refuse a call whose request names a suppressed person (email, phone or LinkedIn profile).
    `path` is the target as the caller wrote it; each segment may be a profile slug."""
    state = _state(endpoint)
    if state is None:
        return
    k, digests = state
    if path and rules.blocked_path(unquote(path), k, digests):
        raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT)
    fields = _linkedin_fields(endpoint)
    if any(rules.blocked(_decode(p), k, digests) or rules.blocked_fields(_decode(p), fields, k, digests)
           for p in parts if p):
        raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT)


def _sniffed(body: bytes) -> bytes | None:
    """The decoded bytes of an answer whose own bytes say gzip or zlib, or None when they do not or
    it will not decode (then it is read as it is)."""
    if body[:2] == b"\x1f\x8b":
        return _decompress_for_scan(body, "gzip")
    if len(body) > 1 and body[0] == 0x78 and body[1] in (0x01, 0x5E, 0x9C, 0xDA):
        return _decompress_for_scan(body, "deflate")
    return None


def check_answer(endpoint: dict | None, body: bytes | str, content_encoding: str = "") -> None:
    """Refuse an answer that carries a suppressed person's email or phone. A compressed answer is
    searched decoded; one that cannot be decoded whole within the scan bound is refused too."""
    state = _state(endpoint)
    if state is None or not body:
        return
    k, digests = state
    if isinstance(body, bytes) and not content_encoding and (sniffed := _sniffed(body)) is not None:
        body = sniffed  # a stored replay keeps compressed bytes without their header
    elif isinstance(body, bytes) and content_encoding:
        decoded = _decompress_for_scan(body, content_encoding)
        if decoded is None:
            raise CallFailure("suppression_unavailable", status_code=503, detail=UNSCANNABLE)
        body = decoded
    if rules.blocked(_decode(body), k, digests, kinds=rules.ANSWER_KINDS):
        raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT)


# Stands for "an endpoint that can name a person" where the target is not one catalog row.
PEOPLE = {"id": "", "domain": "people"}


def watches_replay(endpoint: dict | None) -> bool:
    """A replayed answer is checked unless its target is a catalog endpoint that cannot name a
    person: a hub tool's or a team tool's stored answer may carry what its steps returned."""
    return enabled() and (endpoint is None or rules.applies(endpoint))


def watches(endpoint: dict | None) -> bool:
    """Whether calls to this endpoint are checked at all (feature on, endpoint can name a person)."""
    return enabled() and endpoint is not None and rules.applies(endpoint)


def withheld(endpoint: dict | None, request_parts: tuple[str, ...], answer_text: str,
             path: str = "") -> str | None:
    """Why a stored call's request and answer must not be shown again, or None: one names a person
    on the list, or the list cannot be read on a checked endpoint (fail closed)."""
    try:
        check_request(endpoint, *request_parts, path=path)
        check_answer(endpoint, answer_text)
    except CallFailure as exc:
        return ("withheld: this person asked treg not to return their contact details"
                if exc.kind == "opted_out" else "withheld: treg cannot check its opt-out list right now")
    return None


def endpoint_for(endpoint_id: str | None) -> dict | None:
    """The catalog row a stored call was made to, or None for a team or hub tool."""
    return catalog_store.load().by_id.get(endpoint_id or "") if endpoint_id else None
