"""People suppression on the call path: the list held in memory, and the two checks.

Each worker keeps the suppressed digests in memory and reloads them in the background every
`suppression_refresh_s`, so a call never reads the database for them and holds no connection for
them. A worker reads the list once before it serves; a failed reload keeps the last list, for up to
three intervals. A worker that has never loaded it, or whose list is older than that, refuses people
endpoints until a reload lands (fail closed), and so does one with the feature on but no key. Every
other endpoint is untouched.
"""
from __future__ import annotations

import asyncio
import logging
import time
import zlib
from collections import OrderedDict, deque
from urllib.parse import unquote, unquote_plus, urlsplit

from sqlalchemy import select

from ... import oauth_providers
from ...config import get_settings
from ...domain import suppression as rules
from ...domain.catalog import store as catalog_store
from ...infra.db import session_maker
from ...models import PeopleSuppression
from .evidence import _decompress_for_scan
from .resolve import vendor_path_endpoint
from .types import CallFailure

READ_TIMEOUT_S = 2.0
INLINE_SCAN_MAX = 64 * 1024  # bytes scanned on the event loop; a larger scan runs in a thread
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
OPTED_OUT_ANSWER = {
    "error": "opted_out",
    "message": ("This person asked treg not to return their contact details. "
                "treg withheld the provider's answer, and you were not charged."),
}
TOO_LARGE = {
    "error": "suppression_body_too_large",
    "message": ("This request is too large for treg to check against its opt-out list; "
                "send fewer people per call. Not charged."),
}
REFUSAL_LIMIT = {
    "error": "suppression_refusal_limit",
    "message": ("Too many answers for your team named people who opted out of treg, and treg paid "
                "for each one. Calls like this on treg's key wait until Retry-After. Not charged."),
}
UNAVAILABLE = {
    "error": "suppression_unavailable",
    "message": "treg cannot check its opt-out list right now; not charged, try again shortly.",
}


class _List:
    def __init__(self) -> None:
        self.digests: frozenset[tuple[str, str]] = frozenset()
        self.loaded = False
        self.loaded_at = 0.0
        self.next_refresh = 0.0
        self.task: asyncio.Task | None = None

    async def refresh(self) -> None:
        try:
            async with asyncio.timeout(READ_TIMEOUT_S), session_maker() as db:
                rows = (await db.execute(select(PeopleSuppression.kind, PeopleSuppression.digest))).all()
        except Exception:  # a failed or timed-out read keeps the last list
            log.warning("suppression list refresh failed", exc_info=True)
            return
        digests = frozenset((kind, digest) for kind, digest in rows)
        if digests != self.digests:
            _paid.clear()  # a remove may make a remembered refusal wrong
        self.digests = digests
        self.loaded, self.loaded_at = True, _clock()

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
_PAID_MAX = 10_000
# (team, params hash) -> when to forget it; and each team's recent paid refusals.
_paid: OrderedDict[tuple[int, str], float] = OrderedDict()
_paid_by_team: dict[int, deque[float]] = {}


def note_paid_refusal(org_id: int | None, params_hash: str) -> None:
    """An answer was refused after treg paid the provider for it. Remember the request, so a repeat
    is refused before the provider is asked, and count it against the team's hourly allowance."""
    if org_id is None or not params_hash:
        return
    now = _clock()
    _paid[(org_id, params_hash)] = now + get_settings().suppression_repeat_ttl_s
    _paid.move_to_end((org_id, params_hash))
    while len(_paid) > _PAID_MAX:
        _paid.popitem(last=False)
    recent = _paid_by_team.setdefault(org_id, deque())
    while recent and recent[0] <= now - 3600:
        recent.popleft()
    recent.append(now)
    while len(_paid_by_team) > _PAID_MAX:
        _paid_by_team.pop(next(iter(_paid_by_team)))


def check_repeat(org_id: int | None, params_hash: str) -> None:
    """Before treg pays a provider on a checked endpoint: refuse a request whose answer was just
    refused, and a team past its hourly count of paid refusals."""
    if org_id is None:
        return
    now = _clock()
    if (until := _paid.get((org_id, params_hash))) is not None:
        if until > now:
            raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT)
        _paid.pop((org_id, params_hash), None)
    recent = _paid_by_team.get(org_id)
    if not recent:
        return
    while recent and recent[0] <= now - 3600:
        recent.popleft()
    if len(recent) >= get_settings().suppression_paid_refusals_per_hour:
        raise CallFailure("suppression_refusal_limit", status_code=429, detail=REFUSAL_LIMIT,
                          retry_after_s=max(1, int(recent[0] + 3600 - now) + 1))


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


async def keep_fresh() -> None:
    """Reload the list every interval whether or not people calls arrive, so a new row is live
    within one interval on every worker. Runs for the life of the process."""
    while True:
        await asyncio.sleep(get_settings().suppression_refresh_s)
        _list.next_refresh = _clock() + get_settings().suppression_refresh_s
        await _list.refresh()


def _too_old() -> bool:
    """A list no reload has replaced for three intervals: new rows may be missing, so fail closed."""
    return _clock() - _list.loaded_at > 3 * get_settings().suppression_refresh_s + READ_TIMEOUT_S


def reset() -> None:
    global _list, _POLLS
    _FIELDS.clear()
    _paid.clear()
    _paid_by_team.clear()
    _POLLS = (None, frozenset())
    if _list.task is not None and not _list.task.done():
        try:
            _list.task.cancel()
        except RuntimeError:  # its loop already closed (between isolated tests)
            pass
    _list = _List()


def _state(endpoint: dict | None) -> tuple[bytes, frozenset[tuple[str, str]]] | None:
    """The key and digests to check this endpoint against, None when nothing is to be checked.
    Raises when the endpoint must be checked but cannot be."""
    if not enabled() or endpoint is None or not _checked(endpoint):
        return None
    loaded, digests = _list.current()
    k = key()
    if k is None or not loaded or _too_old():
        raise CallFailure("suppression_unavailable", status_code=503, detail=UNAVAILABLE,
                          retry_after_s=5)
    return (k, digests) if digests else None


def _decode(data: bytes | str) -> str:
    return data if isinstance(data, str) else data.decode("utf-8", errors="replace")


_FIELDS: dict[str, frozenset[str]] = {}
_POLLS: tuple[object, frozenset[str]] = (None, frozenset())


def _checked(endpoint: dict) -> bool:
    """`rules.applies`, plus the poll endpoints that collect a checked endpoint's async result."""
    global _POLLS
    if rules.applies(endpoint):
        return True
    catalog = catalog_store.load()
    if _POLLS[0] is not catalog:
        _POLLS = (catalog, rules.poll_endpoints(catalog.by_id.values()))
    return endpoint.get("id") in _POLLS[1]


def _linkedin_fields(endpoint: dict | None) -> frozenset[str]:
    """The endpoint's LinkedIn input fields, worked out once per endpoint per worker."""
    if not endpoint or not endpoint.get("id"):
        return frozenset()
    if (names := _FIELDS.get(endpoint["id"])) is None:
        names = _FIELDS[endpoint["id"]] = rules.linkedin_fields(endpoint)
    return names


def _decoded(text: str) -> tuple[str, ...]:
    """`text`, and its form-decoded reading when it has escapes: a form body or query carries
    `jane%40acme.com`. Both are read, since a literal `+` turns into a space once decoded."""
    return (text, unquote_plus(text)) if "%" in text or "+" in text else (text,)


def _readings(part: bytes | str) -> tuple[str, ...]:
    """Every way a provider may read one request part: gzip or zlib bytes opened, UTF-16 or UTF-32
    text (a NUL byte gives it away) decoded, and each reading form-decoded too."""
    if isinstance(part, str):
        return _decoded(part)
    if (opened := _sniffed(part)) is not None:
        part = opened
    elif _compressed(part):
        # Real gzip or zlib that will not open within the scan bound: refused, never read raw.
        raise CallFailure("suppression_body_too_large", status_code=413, detail=TOO_LARGE)
    texts = [part.decode("utf-8", errors="replace")]
    if b"\x00" in part:
        texts += [part.decode(codec, errors="replace")
                  for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")]
    return tuple(r for t in texts for r in _decoded(t))


def _request_names_someone(k: bytes, digests: frozenset[tuple[str, str]], fields: frozenset[str],
                           path: str, parts: tuple[bytes | str, ...]) -> bool:
    if path and rules.blocked_path(unquote(path), k, digests):
        return True
    return any(rules.blocked(t, k, digests) or rules.blocked_fields(t, fields, k, digests)
               for p in parts if p for t in _readings(p))


def _answer_names_someone(k: bytes, digests: frozenset[tuple[str, str]], body: bytes | str,
                          content_encoding: str) -> bool:
    if isinstance(body, bytes) and not content_encoding and (sniffed := _sniffed(body)) is not None:
        body = sniffed  # a stored replay keeps compressed bytes without their header
    elif isinstance(body, bytes) and not content_encoding and _compressed(body):
        raise CallFailure("suppression_unavailable", status_code=503, detail=UNSCANNABLE)
    elif isinstance(body, bytes) and content_encoding:
        decoded = _decompress_for_scan(body, content_encoding)
        if decoded is None:
            raise CallFailure("suppression_unavailable", status_code=503, detail=UNSCANNABLE)
        body = decoded
    return rules.blocked(_decode(body), k, digests, kinds=rules.ANSWER_KINDS, structural=False)


async def _scan(work, *args, compressed: bool = False) -> bool:
    """Run one scan; a large or compressed one goes to a thread so the worker keeps serving other
    calls (a small compressed answer can open up to the scan bound)."""
    size = sum(len(a) for a in args if isinstance(a, (bytes, str))) + sum(
        len(p) for a in args if isinstance(a, tuple) for p in a if p)
    if size <= INLINE_SCAN_MAX and not compressed:
        return work(*args)
    return await asyncio.to_thread(work, *args)


def declared_too_large(content_length: str | None) -> bool:
    """Whether a declared `Content-Length` is over the scan limit, so the body need not be read."""
    try:
        return int(content_length or 0) > get_settings().suppression_request_max_bytes
    except ValueError:
        return False


def check_request_size(endpoint: dict | None, body: bytes | str, declared_too_large: bool = False) -> None:
    """Refuse a request body too large to scan on an endpoint that is checked. Read before the
    list, so a call is refused the same way whether the list is empty or not."""
    if watches(endpoint) and (declared_too_large or (
            body and len(body) > get_settings().suppression_request_max_bytes)):
        raise CallFailure("suppression_body_too_large", status_code=413, detail=TOO_LARGE)


async def check_request(endpoint: dict | None, *parts: bytes | str, path: str = "") -> None:
    """Refuse a call whose request names a suppressed person (email, phone or LinkedIn profile).
    `path` is the target as the caller wrote it; each segment may be a profile slug."""
    state = _state(endpoint)
    if state is None:
        return
    k, digests = state
    compressed = any(isinstance(p, bytes) and _compressed(p) for p in parts)
    if await _scan(_request_names_someone, k, digests, _linkedin_fields(endpoint), path, parts,
                   compressed=compressed):
        raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT)


def _compressed(body: bytes) -> bool:
    """Whether `body` starts as a gzip or zlib stream (a text body that merely begins `x^` does not)."""
    if body[:2] == b"\x1f\x8b":
        return True
    if len(body) > 1 and body[0] == 0x78 and body[1] in (0x01, 0x5E, 0x9C, 0xDA):
        try:
            zlib.decompressobj().decompress(body[:64])
        except zlib.error:
            return False
        return True
    return False


def _sniffed(body: bytes) -> bytes | None:
    """The decoded bytes of an answer whose own bytes say gzip or zlib, or None when they do not or
    it will not decode (then it is read as it is)."""
    if body[:2] == b"\x1f\x8b":
        return _decompress_for_scan(body, "gzip")
    if len(body) > 1 and body[0] == 0x78 and body[1] in (0x01, 0x5E, 0x9C, 0xDA):
        return _decompress_for_scan(body, "deflate")
    return None


async def check_answer(endpoint: dict | None, body: bytes | str, content_encoding: str = "") -> None:
    """Refuse an answer that carries a suppressed person's email or phone. A compressed answer is
    searched decoded; one that cannot be decoded whole within the scan bound is refused too."""
    state = _state(endpoint)
    if state is None or not body:
        return
    k, digests = state
    compressed = bool(content_encoding) or (isinstance(body, bytes) and (
        body[:2] == b"\x1f\x8b" or body[:1] == b"\x78"))
    if await _scan(_answer_names_someone, k, digests, body, content_encoding, compressed=compressed):
        raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT_ANSWER)


WITHHELD_OPTED_OUT = "withheld: this person asked treg not to return their contact details"
WITHHELD_UNAVAILABLE = "withheld: treg cannot check its opt-out list right now"

# Stands for "an endpoint that can name a person" where the target is not one catalog row.
PEOPLE = {"id": "", "domain": "people"}


def watches_replay(endpoint: dict | None) -> bool:
    """A replayed answer is checked unless its target is a catalog endpoint that cannot name a
    person: a hub tool's or a team tool's stored answer may carry what its steps returned."""
    return enabled() and (endpoint is None or _checked(endpoint))


def watches(endpoint: dict | None) -> bool:
    """Whether calls to this endpoint are checked at all (feature on, endpoint can name a person)."""
    return enabled() and endpoint is not None and _checked(endpoint)


async def withheld(endpoint: dict | None, request_parts: tuple[str, ...], answer_text: str,
                   path: str = "") -> str | None:
    """Why a stored call's request and answer must not be shown again, or None: one names a person
    on the list, or the list cannot be read on a checked endpoint (fail closed). A team or hub
    tool's call (no catalog row) is checked like a replay of it."""
    if not watches_replay(endpoint):
        return None
    endpoint = endpoint or PEOPLE
    try:
        await check_request(endpoint, *request_parts, path=path)
        await check_answer(endpoint, answer_text)
    except CallFailure as exc:
        return WITHHELD_OPTED_OUT if exc.kind == "opted_out" else WITHHELD_UNAVAILABLE
    return None


def endpoint_for(endpoint_id: str | None) -> dict | None:
    """The catalog row a stored call was made to, or None for a team or hub tool."""
    return catalog_store.load().by_id.get(endpoint_id or "") if endpoint_id else None


def stored_request_parts(stored: dict | None) -> tuple[str, ...]:
    """A stored request as the opt-out check reads a live one: its URL as sent and decoded, and
    its body as it was, never re-encoded."""
    url = (stored or {}).get("url") or ""
    return url, unquote(url), unquote_plus(url), (stored or {}).get("body_text") or ""


async def withheld_stored(endpoint_id: str | None, found: dict) -> str | None:
    """`withheld` for an archived call (`archive.resolve_result`): its stored request and answer."""
    stored = found.get("request") or {}
    return await withheld(endpoint_for(endpoint_id), stored_request_parts(stored),
                          (found.get("response") or {}).get("body_text") or "",
                          path=urlsplit(stored.get("url") or "").path)


_HOSTS: tuple[object, dict[str, bool]] = (None, {})


def _people_hosts() -> dict[str, bool]:
    """Every provider host in the catalog -> whether any endpoint on it is checked."""
    global _HOSTS
    catalog = catalog_store.load()
    if _HOSTS[0] is not catalog:
        hosts: dict[str, bool] = {}
        for ep in catalog.by_id.values():
            provider = oauth_providers.get(ep.get("provider") or "")
            base = provider.base_url if provider and provider.base_url else ""
            host = (str(ep.get("host") or "") or urlsplit(base).hostname or "").strip().lower()
            if host:
                hosts[host] = hosts.get(host, False) or _checked(ep)
        _HOSTS = (catalog, hosts)
    return _HOSTS[1]


def endpoint_for_upstream(url: str, method: str, query) -> dict | None:
    """What a call to a team's own tool or a full URL is checked as: the catalog row on that URL
    when there is one, else `PEOPLE` when its host serves checked endpoints, else None."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not _people_hosts().get(host):
        return None
    for name, provider in oauth_providers.REGISTRY.items():
        base = urlsplit(provider.base_url or "")
        base_path = base.path.rstrip("/")
        if (base.hostname or "").lower() != host or not (parts.path + "/").startswith(base_path + "/"):
            continue
        try:
            found = vendor_path_endpoint(f"{name}/{parts.path[len(base_path):].lstrip('/')}", method, query)
        except CallFailure:
            found = None
        if found is not None:
            return found[0] if _checked(found[0]) else None
    return PEOPLE
