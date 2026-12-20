"""The people opt-out list on the call path: held in memory on each worker, and the checks.

Each worker reloads the digests in the background every `suppression_refresh_s`, on a connection
of its own outside every pool, so a call never reads the database for them, holds no connection for
them, and an exhausted pool does not stop a reload. A failed reload keeps the last list for up to
`suppression_max_age_s`; a worker that never loaded it, or whose list is older than that, or that
has the feature on but no key, or a list whose entries its key-check row does not vouch for under
that key, refuses people endpoints (fail closed). Until its first trusted load a worker is not
ready (`ready()`, read by the health check), so a bad deploy takes no traffic. Every other endpoint
is untouched, and with the switch off nothing here reads or starts anything.
"""
from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlsplit

from sqlalchemy import select

from ... import oauth_providers
from ...config import get_settings
from ...domain import suppression as rules
from ...domain.catalog import params as catalog_params
from ...domain.catalog import store as catalog_store
from ...infra.db import own_connection_session
from ...models import PeopleSuppression
from .resolve import QueryValues, vendor_path_endpoint
from .types import CallFailure

CONNECT_TIMEOUT_S = 5.0
STATEMENT_TIMEOUT_S = 5.0
INLINE_SCAN_MAX = 64 * 1024  # bytes scanned on the event loop; a larger scan runs in a thread
_clock = time.monotonic
log = logging.getLogger("treg.suppression")

OPTED_OUT = {
    "error": "opted_out",
    "message": ("This request names a person who has asked not to have their contact details shared "
                "through treg. treg did not send it to the provider and did not charge you. "
                "Remove this person from the request and try again."),
}
COMPRESSED = {
    "error": "suppression_body_compressed",
    "message": ("treg cannot read this request body on a people tool: it is compressed, or it is not "
                "UTF-8 text and has no byte order mark. Send it uncompressed as UTF-8."),
}
UNAVAILABLE = {
    "error": "suppression_unavailable",
    "message": ("treg cannot check people requests right now. Nothing was sent or charged. "
                "Try again in a few seconds."),
}


_KEY_REFUSED = {
    "mismatch": "suppression key check failed: TREG_SUPPRESSION_KEY does not match the list; people endpoints refuse",
    "missing": "suppression list has entries but no key-check row; people endpoints refuse",
}


class _List:
    def __init__(self) -> None:
        self.digests: frozenset[tuple[str, str]] = frozenset()
        self.loaded = False
        self.key_ok = True
        self.trusted_once = False
        self.refused_since_log = 0
        self.refusal_logged_at: float | None = None
        self.loaded_at = 0.0
        self.shrinks = 0
        self.next_refresh = 0.0
        self.task: asyncio.Task | None = None

    async def refresh(self) -> None:
        try:
            async with (asyncio.timeout(CONNECT_TIMEOUT_S + STATEMENT_TIMEOUT_S + 1),
                        own_connection_session(CONNECT_TIMEOUT_S, STATEMENT_TIMEOUT_S) as db):
                rows = (await db.execute(select(PeopleSuppression.kind, PeopleSuppression.digest,
                                                PeopleSuppression.extra_digests))).all()
        except Exception:  # a failed or timed-out read keeps the last list
            log.warning("suppression list refresh failed", exc_info=True)
            return
        stored = next((extra for kind, _, extra in rows if kind == rules.KEYCHECK_KIND), None)
        people = [row for row in rows if row[0] in rules.KINDS]
        state, blocks = rules.key_check_state(stored, key(), bool(people))
        if state == "unconfigured":
            log.error("suppression list loaded but TREG_SUPPRESSION_KEY is not set: people endpoints refuse")
        elif blocks:
            log.error(_KEY_REFUSED[state])
        digests = frozenset((kind, d) for kind, digest, extra in people for d in (digest, *extra.split()))
        if not self.digests <= digests:
            self.shrinks += 1
        self.digests = digests
        self.key_ok, self.loaded, self.loaded_at = not blocks, True, _clock()
        self.trusted_once = self.trusted_once or (not blocks and key() is not None)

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
_HOSTS: tuple[object, dict[str, bool]] = (None, {})
_SLUG_FIELDS: tuple[object, dict[str, frozenset[str]]] = (None, {})
_IDENTITY_FIELDS = ("linkedin_url", "linkedin_handle")  # routing contract fields naming a profile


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
    """A list no reload has replaced for `suppression_max_age_s`: new rows may be missing, so fail
    closed."""
    return _clock() - _list.loaded_at > get_settings().suppression_max_age_s


def ready() -> bool:
    """Whether this worker may take traffic: with the switch off always; with it on, once a load
    has been trusted under a set key. Later failures (a stale list, a key-check row that stops
    vouching) do not undo it: people tools then refuse 503, and the rest of the site stays up."""
    return not enabled() or (key() is not None and _list.trusted_once)


def reset() -> None:
    global _list, _HOSTS, _SLUG_FIELDS
    _HOSTS = (None, {})
    _SLUG_FIELDS = (None, {})
    if _list.task is not None and not _list.task.done():
        try:
            _list.task.cancel()
        except RuntimeError:  # its loop already closed (between isolated tests)
            pass
    _list = _List()


def watches(endpoint: dict | None) -> bool:
    """Whether calls to this endpoint are checked at all (feature on, endpoint labelled people_data)."""
    return enabled() and endpoint is not None and rules.applies(endpoint)


def declared_too_large(content_length: str | None) -> bool:
    """Whether a declared `Content-Length` is over the scan limit, so the body is never read."""
    try:
        return int(content_length or 0) > get_settings().suppression_request_max_bytes
    except ValueError:
        return False


def compressed(content_encoding: str | None) -> bool:
    """A request body sent with a `Content-Encoding` other than identity: treg does not open it."""
    return (content_encoding or "").strip().lower() not in ("", "identity")


def too_large_detail() -> dict:
    mib = get_settings().suppression_request_max_bytes / (1 << 20)
    return {
        "error": "suppression_body_too_large",
        "message": (f"This request body is larger than {mib:g} MiB. treg checks requests to people tools "
                    "before sending them and cannot check one this large. Split it into smaller requests."),
    }


def host_only(endpoint: dict | None) -> bool:
    """Whether a checked call matched no catalog row and is checked only for its host."""
    return bool(endpoint and endpoint.get("host_only"))


def check_body(body: bytes, *, too_large: bool, is_compressed: bool, host_only: bool = False,
               cut: bool = False) -> bytes:
    """The request body to scan. Refuse one on a checked endpoint that cannot be scanned: over the
    size limit (declared or read), compressed, or not text treg can decode. A call checked only for
    its host (no catalog row) sends such a body on unscanned instead, unless reading it stopped
    part way (`cut`), so the rest cannot be sent. Runs before the list, so the answer does not
    depend on it."""
    over = too_large or len(body) > get_settings().suppression_request_max_bytes
    unreadable = is_compressed or (bool(body) and rules.body_text(body) is None)
    if host_only and (over or unreadable) and not cut:
        return b""
    if over:
        raise CallFailure("suppression_body_too_large", status_code=413, detail=too_large_detail())
    if unreadable:
        raise CallFailure("suppression_body_compressed", status_code=415, detail=COMPRESSED)
    return body


def query_pairs(parsed: list[tuple[str, str]], raw_query: str) -> list[tuple[str, str]]:
    """A query's pairs as parsed, plus those whose raw text holds a `+` read keeping it."""
    return [*parsed, *rules.raw_query_pairs(raw_query)]


def scans_off_loop(query: list[tuple[str, str]], path: str, body: bytes) -> bool:
    """Whether a request is large enough that `check_request` scans it in a thread."""
    return len(body) + len(path) + sum(len(n) + len(v) for n, v in query) > INLINE_SCAN_MAX


def slug_fields(endpoint: dict) -> frozenset[str]:
    """The request fields of this endpoint that hold a LinkedIn profile: those its routing adapter
    fills from a LinkedIn identity (its `linkedin_url` / `linkedin_handle` targets) and those its
    catalog row declares `linkedin: true`, without the `queryParams.` / `body.` / `pathParams.`
    prefix, as `rules.field_key` keys. Built once per catalog load."""
    global _SLUG_FIELDS
    catalog = catalog_store.load()
    if _SLUG_FIELDS[0] is not catalog:
        built: dict[str, set[str]] = {}
        for eid, adapter in (getattr(catalog, "adapters", None) or {}).items():
            built.setdefault(eid, set()).update(
                rules.field_key(target.split(".", 1)[1]) for name, target in adapter.in_map.items()
                if name in _IDENTITY_FIELDS and "." in target)
        for eid, row in catalog.by_id.items():
            built.setdefault(eid, set()).update(_declared_linkedin(row.get("input") or {}))
        _SLUG_FIELDS = (catalog, {eid: frozenset(keys) for eid, keys in built.items() if keys})
    return _SLUG_FIELDS[1].get(str(endpoint.get("id") or ""), frozenset())


def _declared_linkedin(inp: dict) -> set[str]:
    """The `field_key` keys of the parameters a row declares `linkedin: true`, a nested one by its
    dotted path; an array's items add no segment, as the request scan reads a JSON array."""
    found: set[str] = set()
    blocks = [inp.get("queryParams"), inp.get("pathParams"), catalog_params.body_fields(inp.get("body"))[0]]
    stack = [(spec, (name,)) for block in blocks if isinstance(block, dict) for name, spec in block.items()]
    while stack:
        spec, path = stack.pop()
        if not isinstance(spec, dict):
            continue
        if spec.get("linkedin") is True:
            found.add(rules.field_key(".".join(path)))
        if isinstance(props := spec.get("properties"), dict):
            stack.extend((child, (*path, name)) for name, child in props.items())
        if isinstance(spec.get("items"), dict):
            stack.append((spec["items"], path))
    return found


def looks_up_companies(endpoint: dict) -> bool:
    """Whether the endpoint looks up companies, so a plain list of emails or phones in its answer is a
    company's staff, not one person's contacts."""
    return str(endpoint.get("capability") or "").startswith("companies.")


REFUSAL_LOG_EVERY_S = 60.0


def _note_refusal(reason: str) -> None:
    """One log line per worker per `REFUSAL_LOG_EVERY_S` while people tools refuse 503, with the
    count since the last line: the production alert reads it."""
    _list.refused_since_log += 1
    now = _clock()
    if _list.refusal_logged_at is None or now - _list.refusal_logged_at >= REFUSAL_LOG_EVERY_S:
        log.error("event=suppression_unavailable reason=%s refused=%d", reason, _list.refused_since_log)
        _list.refusal_logged_at, _list.refused_since_log = now, 0


async def check_request(endpoint: dict, query: list[tuple[str, str]], path: str, body: bytes,
                        content_type: str) -> None:
    """Refuse a call whose request names an opted-out person. Fails closed when the list cannot be
    trusted. A request over `INLINE_SCAN_MAX` is scanned and its identifiers digested in a thread."""
    loaded, digests = _list.current()
    k = key()
    reason = ("no_key" if k is None else "not_loaded" if not loaded else
              "key_refused" if not _list.key_ok else "too_old" if _too_old() else None)
    if reason is not None:
        _note_refusal(reason)
        raise CallFailure("suppression_unavailable", status_code=503, detail=UNAVAILABLE,
                          retry_after_s=5)
    if not digests:
        return
    fields, template = slug_fields(endpoint), str(endpoint.get("path") or "")

    def names_someone() -> bool:
        found = rules.request_identifiers(query, path, body, content_type, fields, template,
                                          linkedin_tool=rules.linkedin_tool(endpoint))
        return any(is_listed(k, digests, kind, norm) for kind, norm in found)

    if await asyncio.to_thread(names_someone) if scans_off_loop(query, path, body) else names_someone():
        raise CallFailure("opted_out", status_code=451, detail=OPTED_OUT)


def loaded() -> bool:
    """Whether this process has read the list at least once."""
    return _list.loaded


def list_shrinks() -> int:
    """How many reloads of this worker's list lost an entry: what is remembered about the list
    before then is stale."""
    return _list.shrinks


def is_listed(k: bytes, digests: frozenset[tuple[str, str]], kind: str, norm: str) -> bool:
    """Whether one normalized identifier is on the list held as `digests` under key `k`."""
    return (kind, rules.digest(k, kind, norm)) in digests


def trusted_list() -> tuple[bytes, frozenset[tuple[str, str]]] | None:
    """The key and the digests, without starting a reload; None when the switch is off, the key is
    unset, or the list is not loaded, not vouched for or too old."""
    if not enabled():
        return None
    k = key()
    if k is None or not _list.loaded or not _list.key_ok or _too_old():
        return None
    return k, _list.digests


def seen_elsewhere(query: list[tuple[str, str]], path: str) -> bool:
    """Whether the query or path names an opted-out person. False when the switch is off, the key is
    unset or the list is not loaded or too old; never raises, never reads a body."""
    try:
        if not enabled():
            return False
        k = key()
        if k is None or not _list.loaded or not _list.key_ok or _too_old() or not _list.digests:
            return False
        return any(is_listed(k, _list.digests, kind, norm)
                   for kind, norm in rules.query_path_identifiers(query, path))
    except Exception:
        log.warning("suppression seen_elsewhere failed", exc_info=True)
        return False


def _people_hosts() -> dict[str, bool]:
    """Every host that serves at least one people_data catalog row, with whether every such row on
    it is a LinkedIn tool, built once per catalog load."""
    global _HOSTS
    catalog = catalog_store.load()
    if _HOSTS[0] is not catalog:
        hosts: dict[str, bool] = {}
        for ep in catalog.by_id.values():
            if not rules.applies(ep):
                continue
            provider = oauth_providers.get(ep.get("provider") or "")
            base = provider.base_url if provider and provider.base_url else ""
            host = (str(ep.get("host") or "") or (urlsplit(base).hostname or "")).strip().lower()
            named = {host} if host else set()
            if provider:
                named.update(h for old in provider.legacy_base_urls if (h := (urlsplit(old).hostname or "").lower()))
            for h in named:
                hosts[h] = hosts.get(h, True) and rules.linkedin_tool(ep)
        _HOSTS = (catalog, hosts)
    return _HOSTS[1]


def endpoint_for_upstream(url: str, method: str, query: QueryValues) -> dict | None:
    """What a call to a team's own tool or a full URL is checked as: the catalog row on that URL when
    there is one (its own label decides, so a removal row is never checked); else a bare people_data
    marker when the host serves any people_data row (a LinkedIn one when every such row there is a
    LinkedIn tool or the URL path names `linkedin`); else None."""
    if not isinstance(query, QueryValues):
        query = QueryValues(tuple(query or ()))
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    hosts = _people_hosts()
    if host not in hosts:
        return None
    for name, provider in oauth_providers.REGISTRY.items():
        for root in (provider.base_url or "", *provider.legacy_base_urls):
            base = urlsplit(root)
            base_path = base.path.rstrip("/")
            if (base.hostname or "").lower() != host or not (parts.path + "/").startswith(base_path + "/"):
                continue
            try:
                found = vendor_path_endpoint(f"{name}/{parts.path[len(base_path):].lstrip('/')}", method, query)
            except CallFailure:
                found = None
            if found is not None:
                return found[0] if rules.applies(found[0]) else None
    linkedin = hosts[host] or "linkedin" in parts.path.lower()
    marker = {"people_data": True, "host_only": True}
    return {**marker, "platform": "linkedin"} if linkedin else marker
