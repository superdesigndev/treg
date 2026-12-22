"""The sponsored service's routes: `/call/` for the requests the main service forwards, and a health
check. Each caller is `require_member`'s answer, unchanged, with its `SponsoredCall` read beside it,
kept a minute per credential (docs/context/architecture/policy-extensions.md, "The sponsored
service")."""
from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from .. import policy
from ..application.call.sponsored import read_sponsored_call
from ..application.call.types import CallerSnapshot, SponsoredCall
from ..application.catalog_reader import CatalogReader
from ..client_ip import FORWARDED_ASN_HEADER, FORWARDED_IP_HEADER, SPONSORED_FORWARD_HEADER
from ..config import get_settings
from ..domain.identity import session as identity_session
from ..domain.identity.access import require_member
from ..infra.db import answers_db_busy, session_maker
from .call import run_sponsored_call

FORWARD_HEADER = SPONSORED_FORWARD_HEADER
CLIENT_IP_HEADER = FORWARDED_IP_HEADER
CLIENT_ASN_HEADER = FORWARDED_ASN_HEADER
NOT_FORWARDED = "this service answers only requests the main service forwards"
MISCONFIGURED = "sponsored_misconfigured"
_ASN = re.compile(r"[0-9]{1,10}")
_log = logging.getLogger("treg")

KEEP_S = 60.0
KEEP_REFUSAL_S = 5.0
READ_TIMEOUT_S = 1.0
MAX_CALLERS = 10_000
MAX_REFUSALS = 1_000
MAX_READS = 4
_clock = time.monotonic

Known = tuple[CallerSnapshot, SponsoredCall]


async def healthz() -> dict:
    return {"ok": True}


async def sponsored_call(rest: str, request: Request):
    client_ip, client_asn = _forwarded_client(request)
    request.state.sponsored_forwarded = True
    try:
        caller, sponsored = await request.app.state.sponsored_callers.get(request)
    except HTTPException:
        raise
    except Exception as exc:
        if answers_db_busy(exc):
            raise
        if not isinstance(exc, TimeoutError):
            _log.warning("event=sponsored_caller_unread error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, headers={"Retry-After": str(policy.SPONSOR_UNAVAILABLE.retry_after_s)}, detail={
            "error": "sponsored_unavailable", "message": policy.SPONSOR_UNAVAILABLE.message}) from None
    return await run_sponsored_call(rest, request, caller, sponsored,
                                    client_ip=client_ip, client_asn=client_asn)


def callers_of(app) -> SponsoredCallers:
    """The callers `app` remembers."""
    callers = getattr(app.state, "sponsored_callers", None)
    if callers is None:
        callers = app.state.sponsored_callers = SponsoredCallers()
    return callers


async def remembered(who_reads: CatalogReader, callers: SponsoredCallers) -> Known | None:
    """`who_reads` as `sponsored_call` knows it, kept the same minute, for what the catalog shows of
    sponsored endpoints: None when it names no treg token or session, it is refused, or the read
    takes too long or fails (a database that refuses connections, a full pool), which is logged
    once with its type: the page then answers without numbers, as it does without a caller."""
    credential = _Credential(who_reads.token, who_reads.org, who_reads.session)
    if not (credential.token or credential.session):
        return None
    try:
        return await callers.get_for(credential)
    except (HTTPException, TimeoutError):
        return None
    except Exception as exc:  # noqa: BLE001 - what the catalog shows never fails the page
        _log.warning("event=sponsored_caller_unread error=%s", type(exc).__name__)
        return None


def already_known(who_reads: CatalogReader, callers: SponsoredCallers) -> Known | None:
    """`who_reads` as `remembered` kept it this minute, or None. Never reads."""
    credential = _Credential(who_reads.token, who_reads.org, who_reads.session)
    return callers.cached(credential) if credential.token or credential.session else None


def _forwarded_client(request: Request) -> tuple[str, str]:
    """The client's address and ASN as the main service saw them, read only once the request has
    proved it was forwarded; "" when absent or malformed."""
    expected = get_settings().sponsored_forward_token.encode()
    sent = request.headers.get(FORWARD_HEADER, "").encode()
    if not expected or not hmac.compare_digest(sent, expected):
        raise HTTPException(status_code=403, detail=NOT_FORWARDED, headers={"X-Treg-Error-Code": MISCONFIGURED})
    try:
        client_ip = str(ipaddress.ip_address(request.headers.get(CLIENT_IP_HEADER, "").strip()))
    except ValueError:
        client_ip = ""
    asn = request.headers.get(CLIENT_ASN_HEADER, "").strip()
    return client_ip, asn if _ASN.fullmatch(asn) else ""


@dataclass(frozen=True)
class _Credential:
    token: str
    org: str
    session: str

    @classmethod
    def of(cls, request: Request) -> _Credential:
        return cls(request.headers.get("x-treg-token", ""), request.headers.get("x-treg-org", ""),
                   request.cookies.get("treg_session", ""))

    def key(self) -> bytes:
        """What the credential proves, so each call of one MCP OAuth connection, which mints a new
        identity token with its own `exp` (`mcp._grant`), is the same caller. A token only
        verifies here while it is live, so an expired one never reaches a cached caller, and every
        claim `require_member` decides on (user, token version, team, scope, SSO team) is in the
        key. Any other credential is keyed on its bytes."""
        claims = identity_session.read_identity_claims(self.token)
        proves: Any = self.token
        if claims is not None and claims.get("aud") == identity_session.IDENTITY_AUDIENCE and "exp" in claims:
            proves = {name: value for name, value in claims.items() if name != "exp"}
        return hashlib.sha256(json.dumps([proves, self.org, self.session], sort_keys=True).encode()).digest()


class SponsoredCallers:
    """A caller is kept `KEEP_S` from when it was read, a refusal `KEEP_REFUSAL_S`, each in its own
    bounded store so refusals never push a caller out. Misses for one credential share one read,
    at most `MAX_READS` reads run at once, and a read not done in `READ_TIMEOUT_S`, waiting for its
    turn included, raises `TimeoutError`."""

    def __init__(self) -> None:
        self._known: OrderedDict[bytes, tuple[float, Known]] = OrderedDict()
        self._refused: OrderedDict[bytes, tuple[float, tuple[int, Any, dict | None]]] = OrderedDict()
        self._reading: dict[bytes, asyncio.Task[Known]] = {}
        self._reads = asyncio.Semaphore(MAX_READS)

    async def get(self, request: Request) -> Known:
        return await self.get_for(_Credential.of(request))

    def cached(self, credential: _Credential) -> Known | None:
        """The caller already kept for `credential`, or None. Never reads."""
        return _fresh(self._known, credential.key())

    async def get_for(self, credential: _Credential) -> Known:
        key = credential.key()
        if (known := _fresh(self._known, key)) is not None:
            return known
        if (refused := _fresh(self._refused, key)) is not None:
            raise HTTPException(*refused)
        task = self._reading.get(key)
        if task is None:
            task = asyncio.create_task(self._read(credential, key))
            self._reading[key] = task
            task.add_done_callback(functools.partial(self._read_done, key))
        return await asyncio.shield(task)

    async def _read(self, credential: _Credential, key: bytes) -> Known:
        try:
            async with asyncio.timeout(READ_TIMEOUT_S), self._reads:
                async with session_maker() as db:
                    member = await require_member(None, credential.token, credential.org,
                                                  credential.session, db)
                    caller = CallerSnapshot.capture(member)
                known = caller, await read_sponsored_call(caller)
        except HTTPException as exc:
            _keep(self._refused, key, (exc.status_code, exc.detail, exc.headers), KEEP_REFUSAL_S, MAX_REFUSALS)
            raise
        _keep(self._known, key, known, KEEP_S, MAX_CALLERS)
        return known

    def _read_done(self, key: bytes, task: asyncio.Task[Known]) -> None:
        self._reading.pop(key, None)
        if not task.cancelled():
            task.exception()


def _fresh(entries: OrderedDict, key: bytes) -> Any:
    entry = entries.get(key)
    if entry is None:
        return None
    until, value = entry
    if until <= _clock():
        del entries[key]
        return None
    entries.move_to_end(key)
    return value


def _keep(entries: OrderedDict, key: bytes, value: Any, keep_s: float, limit: int) -> None:
    entries[key] = (_clock() + keep_s, value)
    entries.move_to_end(key)
    while len(entries) > limit:
        entries.popitem(last=False)
