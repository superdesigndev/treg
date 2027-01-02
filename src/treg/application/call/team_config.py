"""A team's setup, kept in this process and checked against its version on every call
(docs/context/architecture/multi-tenancy.md, "The team snapshot").

`current` reads the team's version (`infra/team_config_version.py`) in one statement and answers the
snapshot built at exactly that version, or builds it. A change committed before the call began is
therefore always seen. Off (`team_config_cache`), or for a team too large to keep, it answers None
and the call reads each table as it always did.

Metadata only: a credential's value is never in it. A call on the team's own key reads that one row
by id when it uses it.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import oauth
from ...config import get_settings
from ...domain.connections.team_secrets import select_team_secrets
from ...domain.governance.access import DenyRuleView
from ...infra import team_config_version as versions
from ...infra.db import autocommit_connection, session_maker
from ...models import CapabilityPin, DenyRule, Secret, Tool

# A snapshot is read again after this long whatever its version says: the bound on a change made
# without moving the version (SQL sent by hand, a process of a build that does not know the table).
KEEP_S = 60.0
# A step this long after the version was read reads it again, whatever came between.
RECHECK_S = 0.25
MAX_TEAMS = 10_000
MAX_BYTES = 32 * 1024 * 1024
MAX_TEAM_BYTES = 4 * 1024 * 1024
_ROW_BYTES = 1_000      # a view's own size, beside its texts and bindings
_clock = time.monotonic


@dataclass(frozen=True, slots=True)
class ToolView:
    """A `Tool` as the call path reads it: shared between calls, so nothing in it can be changed."""

    id: int
    org_id: int
    name: str
    owner: str
    base_url: str
    host: str
    bindings: tuple[Mapping[str, Any], ...]
    project_id: int | None


@dataclass(frozen=True, slots=True)
class SecretView:
    """A team's `Secret` without its value. `refreshable` is never None for an oauth credential."""

    id: int
    org_id: int
    name: str
    owner: str
    kind: str
    provider: str
    authorization_method: str
    granted_scopes: str
    resource_ref: str
    expires_at: datetime | None
    refreshable: bool | None
    end_user_id: None


@dataclass(frozen=True, slots=True)
class Snapshot:
    version: versions.Version
    built_at: float   # when its read began
    bytes: int
    tools: tuple[ToolView, ...]
    secrets: Mapping[int, SecretView]   # newest first
    pins: Mapping[str, str]
    deny_rules: tuple[DenyRuleView, ...]


@dataclass(slots=True)
class TeamConfig:
    """The snapshot one call uses, shaped as `resolve.CatalogCredentials`, whose readers take it."""

    org_id: int
    snapshot: Snapshot
    checked_at: float   # when this call last began to compare the version

    @property
    def tools(self) -> tuple[ToolView, ...]:
        return self.snapshot.tools

    @property
    def secrets(self) -> Mapping[int, SecretView]:
        return self.snapshot.secrets

    @property
    def pins(self) -> Mapping[str, str]:
        return self.snapshot.pins

    def deny_rules_for(self, user_id: int) -> tuple[DenyRuleView, ...]:
        """`access_policy.caller_deny_rules`: the team's rules and the ones aimed at this member."""
        return tuple(rule for rule in self.snapshot.deny_rules if rule.user_id in (None, user_id))

    async def body(self, reading: Awaitable[Any]) -> Any:
        """Read the request body. When that had to wait for the caller, the version read before it is
        no longer the one to act on: the next `recheck` reads it again. A body that has already
        arrived is read without the event loop turning, and costs nothing."""
        waited: list[bool] = []
        turn = asyncio.get_running_loop().call_soon(waited.append, True)
        try:
            return await reading
        finally:
            turn.cancel()
            if waited:
                self.checked_at = float("-inf")

    async def recheck(self) -> None:
        """Before a step that used to read its rows itself: compare the version again when the body
        was waited for since (`body`), or when the last comparison is not recent, so the call never
        acts on rows older than that step would have read."""
        now = _clock()
        if now - self.checked_at > RECHECK_S:
            version = await _read_version(self.org_id)
            if not _usable(self.snapshot, version):
                self.snapshot = await _built(self.org_id, version)
            self.checked_at = now


_kept: OrderedDict[int, Snapshot] = OrderedDict()
_kept_bytes = 0
_too_large: dict[int, float] = {}   # team -> when to try again
_building: dict[int, asyncio.Task[Snapshot]] = {}


async def current(org_id: int | None) -> TeamConfig | None:
    """The team's setup as of now, or None when the call must read it itself."""
    if org_id is None or not get_settings().team_config_cache:
        return None
    now = _clock()
    if (until := _too_large.get(org_id)) is not None:
        if now < until:
            return None
        del _too_large[org_id]
    version = await _read_version(org_id)
    snapshot = _kept.get(org_id)
    if snapshot is not None and _usable(snapshot, version):
        _kept.move_to_end(org_id)
    else:
        snapshot = await _built(org_id, version)
    return TeamConfig(org_id, snapshot, now)


async def _read_version(org_id: int) -> versions.Version:
    async with autocommit_connection() as connection:
        return await versions.read(connection, org_id)


def _usable(snapshot: Snapshot, version: versions.Version) -> bool:
    return snapshot.version == version and _clock() - snapshot.built_at < KEEP_S


async def _built(org_id: int, version: versions.Version) -> Snapshot:
    """A snapshot no older than `version`. Concurrent misses share one read; a read that began
    before the change this caller saw is not good enough for it."""
    while True:
        task = _building.get(org_id)
        # A finished read is still listed until its callback runs, and awaiting it does not yield.
        joined = task is not None and not task.done()
        if not joined:
            task = asyncio.create_task(_build(org_id))
            _building[org_id] = task
            task.add_done_callback(lambda done: _build_done(org_id, done))
        snapshot = await asyncio.shield(task)
        # Built by this caller's own read, it began after the version was read.
        if not joined or all(have >= seen for have, seen in zip(snapshot.version, version)):
            return snapshot


def _build_done(org_id: int, task: asyncio.Task) -> None:
    if _building.get(org_id) is task:
        del _building[org_id]
    if not task.cancelled():
        task.exception()   # each asker raises it; nobody asking any more is not a lost error


async def _build(org_id: int) -> Snapshot:
    began = _clock()
    async with session_maker() as db:
        if db.get_bind().dialect.name == "postgresql":
            # One moment for the version and every row, so no credential is seen without the tool
            # that restricts it. Where each statement sees its own moment the version still comes
            # first: a change in between leaves an old number, and the next call reads again.
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        version = await versions.read(db, org_id)
        tools = (await db.execute(_columns(select, Tool).where(Tool.org_id == org_id)
                                  .order_by(Tool.id))).all()
        secrets = (await db.execute(_columns(select_team_secrets, Secret).where(Secret.org_id == org_id)
                                    .order_by(Secret.id.desc()))).all()
        pins = (await db.execute(_columns(select, CapabilityPin).where(CapabilityPin.org_id == org_id)
                                 .order_by(CapabilityPin.id))).all()
        rules = (await db.execute(_columns(select, DenyRule).where(DenyRule.org_id == org_id)
                                  .order_by(DenyRule.id))).all()
        renewable = await _unrecorded_renewable(db, secrets)
    tool_views = tuple(ToolView(**{**row._mapping, "bindings": tuple(
        MappingProxyType(binding) for binding in row.bindings or ())}) for row in tools)
    secret_views = {row.id: SecretView(**{**row._mapping, "refreshable": renewable.get(row.id, row.refreshable)})
                    for row in secrets}
    first_pins: dict[str, str] = {}
    for pin in pins:
        first_pins.setdefault(pin.capability, pin.provider)
    snapshot = Snapshot(
        version=version, built_at=began, bytes=_bytes(tools) + _bytes(secrets) + _bytes(pins) + _bytes(rules),
        tools=tool_views, secrets=MappingProxyType(secret_views), pins=MappingProxyType(first_pins),
        deny_rules=tuple(DenyRuleView(
            user_id=rule.user_id, project_id=rule.project_id, host=rule.host,
            path_prefix=rule.path_prefix, method=rule.method, note=rule.note) for rule in rules))
    _keep(org_id, snapshot)
    return snapshot


def _columns(select_from: Callable[..., Any], model: type) -> Any:
    return select_from(*(getattr(model, name) for name in versions.REMEMBERED[model.__tablename__]))


async def _unrecorded_renewable(db: AsyncSession, secrets: Sequence[Any]) -> dict[int, bool]:
    """Whether treg can renew each oauth credential stored before `Secret.refreshable` existed: the
    answer `oauth.secret_is_refreshable` reads from the value, which the snapshot never holds."""
    ids = [row.id for row in secrets if row.kind == "oauth" and row.refreshable is None]
    if not ids:
        return {}
    rows = (await db.execute(select_team_secrets().where(Secret.id.in_(ids)))).scalars()
    return {row.id: oauth.secret_is_refreshable(row) for row in rows}


def _bytes(rows: Sequence[Any]) -> int:
    """A generous estimate of what the rows' views take in memory."""
    return sum(_ROW_BYTES + sum(
        2 * len(value) if isinstance(value, str) else 6 * len(json.dumps(value)) if isinstance(value, list) else 0
        for value in row) for row in rows)


def _keep(org_id: int, snapshot: Snapshot) -> None:
    global _kept_bytes
    if (old := _kept.pop(org_id, None)) is not None:
        _kept_bytes -= old.bytes
    if snapshot.bytes > MAX_TEAM_BYTES:
        if len(_too_large) >= MAX_TEAMS:
            _too_large.clear()
        _too_large[org_id] = _clock() + KEEP_S
        return
    _kept[org_id] = snapshot
    _kept_bytes += snapshot.bytes
    while len(_kept) > MAX_TEAMS or _kept_bytes > MAX_BYTES:
        _kept_bytes -= _kept.popitem(last=False)[1].bytes


def clear() -> None:
    global _kept_bytes
    _kept.clear()
    _kept_bytes = 0
    _too_large.clear()
    _building.clear()


async def drain() -> None:
    """Wait out every read still going, those whose askers gave up included."""
    while _building:
        await asyncio.gather(*_building.values(), return_exceptions=True)
