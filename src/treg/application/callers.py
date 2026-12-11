"""Who a token is, kept a minute (docs/context/architecture/multi-tenancy.md, "The caller cache").

The call road and MCP ask here instead of `require_member`. An answer is kept `KEEP_S` from when it
was read, keyed on what the credential proves once its signature is checked: the claims of a
short-lived identity token less its expiry, so each MCP tool call's fresh token is the same caller,
and otherwise a hash of the token. Misses for one key share one read. A change this process commits
to a user, team, membership, key or SSO row drops every answer resting on it at once
(`domain.identity.changes`); a change made elsewhere reaches here within `KEEP_S`.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .. import crypto
from ..domain.identity import access, changes
from ..domain.identity import session as identity_session
from ..infra.db import session_maker
from ..models import Org, User
from .call.types import CallerSnapshot

KEEP_S = 60.0
MAX_ENTRIES = 10_000
_clock = time.monotonic

Rows = frozenset[changes.Row]
Read = Callable[[], Awaitable[tuple[Any, Rows | None]]]


@dataclass(frozen=True)
class Grant:
    """An MCP OAuth grant whose user and team both still stand."""

    user_id: int
    token_version: int
    team: str


class _Known:
    def __init__(self) -> None:
        self._entries: OrderedDict[bytes, tuple[float, Any, Rows]] = OrderedDict()
        self._reading: dict[bytes, asyncio.Task] = {}
        self._running: set[asyncio.Task] = set()   # every read still going, forgotten ones too
        self._epoch = 0

    async def get(self, key: bytes, read: Read) -> Any:
        entry = self._entries.get(key)
        if entry is not None:
            until, value, _ = entry
            if until > _clock():
                self._entries.move_to_end(key)
                return value
            del self._entries[key]
        task = self._reading.get(key)
        if task is None:
            task = asyncio.create_task(self._read(key, read))
            self._reading[key] = task
            self._running.add(task)
            task.add_done_callback(functools.partial(self._read_done, key))
        return await asyncio.shield(task)

    async def _read(self, key: bytes, read: Read) -> Any:
        epoch = self._epoch
        value, rows = await read()
        if rows is not None and epoch == self._epoch:
            self._entries[key] = (_clock() + KEEP_S, value, rows)
            self._entries.move_to_end(key)
            while len(self._entries) > MAX_ENTRIES:
                self._entries.popitem(last=False)
        return value

    def _read_done(self, key: bytes, task: asyncio.Task) -> None:
        self._running.discard(task)
        if self._reading.get(key) is task:
            del self._reading[key]
        if not task.cancelled():
            task.exception()

    def forget(self, rows: Rows) -> None:
        self._epoch += 1
        self._reading.clear()
        for key in [key for key, (_, _, on) in self._entries.items() if not on.isdisjoint(rows)]:
            del self._entries[key]

    def clear(self) -> None:
        self._epoch += 1
        self._reading.clear()
        self._entries.clear()

    async def drain(self) -> None:
        """Wait out every read still going, those whose askers gave up included."""
        while self._running:
            await asyncio.gather(*self._running, return_exceptions=True)


_known = _Known()
changes.subscribe(_known.forget)
clear = _known.clear
drain = _known.drain


def _key(kind: str, proves: Any, org: str = "") -> bytes:
    return hashlib.sha256(json.dumps([kind, proves, org], sort_keys=True).encode()).digest()


def _proves(token: str) -> Any:
    claims = identity_session.read_identity_claims(token)
    if claims is not None and claims.get("aud") == identity_session.IDENTITY_AUDIENCE and "exp" in claims:
        return {name: value for name, value in claims.items() if name != "exp"}
    return crypto.hash_token(token)


async def member(token: str, org: str) -> CallerSnapshot:
    """`require_member` for a token and an `X-Treg-Org` value, as a snapshot; raises as it does."""
    return await _known.get(_key("member", _proves(token), org),
                            functools.partial(_read_member, token, org))


async def _read_member(token: str, org: str) -> tuple[CallerSnapshot, Rows]:
    async with session_maker() as db:
        caller = await access.resolve_member(db, token, org, "")
    rows = {("user", caller.user.id), ("org", caller.org.id), ("membership", caller.membership.id)}
    if caller.api_key is not None:
        rows.add(("key", caller.api_key.id))
    return CallerSnapshot.capture(caller), frozenset(rows)


async def granted_team(claims: dict) -> Grant | None:
    """The user and team of a verified MCP OAuth access token's claims, or None when either is gone,
    suspended, or the user revoked their tokens after the grant."""
    proves = {name: value for name, value in claims.items() if name != "exp"}
    return await _known.get(_key("grant", proves), functools.partial(_read_grant, claims))


async def _read_grant(claims: dict) -> tuple[Grant | None, Rows | None]:
    async with session_maker() as db:
        user = await db.get(User, claims["sub"])
        if user is None or user.suspended or user.token_version != claims["tv"]:
            return None, None
        org = await db.get(Org, claims["org"])
        if org is None or org.suspended:
            return None, None
        return (Grant(user.id, user.token_version, org.slug),
                frozenset({("user", user.id), ("org", org.id)}))
