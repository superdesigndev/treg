"""Every read of old calls: those made before the line, kept in an operator's ClickHouse
(docs/context/architecture/old-calls.md).

A read names its team and its filters in a `Scope`, and gets the line its request computed once. It
opens database sessions of its own and closes them before it asks ClickHouse; the caller must hold
no connection either. It returns `CallRecord` objects of no session, which the row builders take as
they take a recent call."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import case, func
from sqlmodel import select

from .. import audit
from ..config import get_settings
from ..domain.governance.usage import day_start_utc
from ..ids import is_sponsored_call_id
from ..infra import clickhouse
from ..domain.governance import call_removals
from ..infra.db import session_maker
from ..domain.identity.access import Caller
from ..models import CallRecord, LedgerEntry
from . import end_users

log = logging.getLogger("treg.old_calls")

UNAVAILABLE = "Older call records are temporarily unavailable. Try again in a moment."
RETRY_AFTER_S = 5

# What is read of a call: all that a reader filters or answers by. Error evidence is not kept there.
COLUMNS = (
    "id", "org_id", "user_email", "tool_name", "method", "path", "status_code", "created_at", "kind",
    "client", "endpoint_id", "provider", "credential_tier", "cost_estimated_micro",
    "cost_observed_micro", "cost_charged_micro", "duration_ms", "response_bytes", "params_hash",
    "refused_by", "call_ref", "budget_dim", "budget_val", "tags", "cached", "archive_key_hash",
    "archive_content_hash", "api_key_id", "api_key_name", "api_key_prefix", "served_call_ref",
    "served_content_hash", "route_cost_hit", "end_user_id",
)
# What a search of a team's whole history reads: a few columns keep each page cheap.
_SEARCHED = ("id", "org_id", "created_at", "path", "call_ref", "archive_key_hash")
# And what a call's object is looked for and checked by, where the request itself is searched.
_SEARCHED_WITH_TEXT = (*_SEARCHED, "endpoint_id", "archive_content_hash", "request_text")
# The order of the activity feed among rows of one moment (routers/activity.py): a call is above a
# local run. Audited polling and a local run's report are no rows of it.
_RANK = "if(kind = 'local_run', 1, 2)"
_IN_FEED = "kind != 'async_poll' AND (kind != 'local_run' OR method = 'GRANT')"
_LOCAL_RUN = "kind = 'local_run' AND method = 'GRANT'"

_MAX_WHOLE = 5_000   # rows of a set that is read whole: past it the answer is a failure, not a part
_MAX_GROUPS = 100_000   # the same for `upstream_by_day`
_REFS = 200          # references that one query looks for
_NEAR_LEDGER = timedelta(days=1)   # around a call's first ledger entry, where it is looked for first
_NEAR_AT_ONCE = timedelta(days=14)   # days that one query for several references covers near their entries
_PER_TEAM = 2   # simultaneous reads of one team in this process: fewer than all of ClickHouse's slots
_WAITING_PER_TEAM = 16   # reads of one team that wait for one of those places: past it the next fails at once
_WAIT_SHARE = 0.4   # of a read's whole time that it may wait for its place, so that the query keeps the rest


class OldCallsUnavailable(Exception):
    """The old part of an answer cannot be read now. Answered as 503, never as a shorter answer."""


@dataclass
class _Team:
    """The reads of one team in this process, those that wait included."""
    places: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_PER_TEAM))
    reads: int = 0


_teams: dict[int, _Team] = {}   # only teams with a read now
_REFUSED_LOG_EVERY_S = 60
_refused_logged: dict[str, tuple[float, int]] = {}   # reason: when it was last logged, refusals since


@dataclass(frozen=True)
class Scope:
    """Whose calls, since when, with the reader's pins and end user. None has a default: leaving a
    filter out is a decision the caller writes down.

    `team_since` bounds every read. An id can be a deleted team's, whose calls are still there
    (SQLite gives the last id again), and a team made after the line has no old call to ask for."""
    org_id: int
    team_since: datetime
    pinned_tags: dict | None
    end_user: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.org_id, int) or self.org_id < 1:   # 0 stands for no team there
            raise ValueError("old calls are read for one team")

    @classmethod
    def of(cls, caller: Caller, end_user: str | None) -> Scope:
        return cls(caller.org_id, caller.org.created_at, caller.membership.pinned_tags, end_user)


def _columns(request_text: bool) -> tuple[str, ...]:
    """What is read of a call. What was asked only where a caller wants it and the table there has it."""
    return (*COLUMNS, "request_text") if request_text and get_settings().old_calls_request_text else COLUMNS


def line() -> datetime | None:
    """The moment that splits the two sources: a call made at or after it is read from this database
    only, an earlier one from ClickHouse only. None when no ClickHouse is configured."""
    s = get_settings()
    return day_start_utc() - timedelta(days=s.old_calls_after_days) if s.old_calls_url else None


async def newest_by_time(scope: Scope, line: datetime, *, limit: int, api_key_id: int | None = None,
                         before: tuple[datetime, int, int] | None = None,
                         only_local_runs: bool = False) -> list[CallRecord]:
    """The feed's order: (created_at, rank, id), newest first, after `before`."""
    where, params = [_LOCAL_RUN if only_local_runs else _IN_FEED], {}
    if before is not None:
        where += ["created_at <= {at:DateTime64(6, 'UTC')}",
                  f"(created_at, {_RANK}, id) < "
                  "({at:DateTime64(6, 'UTC')}, {rank:UInt8}, {before_id:Int64})"]
        params.update(at=before[0], rank=before[1], before_id=before[2])
    return await _read(scope, line, where, params, order=f"created_at DESC, {_RANK} DESC, id DESC",
                       limit=limit, api_key_id=api_key_id)


async def newest_by_id(scope: Scope, line: datetime, *, limit: int, since: datetime | None = None,
                       before_id: int | None = None, api_key_id: int | None = None) -> list[CallRecord]:
    """The order and filters of `GET /calls`."""
    where, params = ["kind != 'async_poll'"], {}
    if before_id is not None:
        where.append("id < {before_id:Int64}")
        params["before_id"] = before_id
    return await _read(scope, line, where, params, order="id DESC", limit=limit, since=since,
                       api_key_id=api_key_id)


async def oldest_by_time(scope: Scope, line: datetime, *, limit: int, since: datetime,
                         after: tuple[datetime, int] | None = None,
                         request_text: bool = False) -> list[CallRecord]:
    """A page of every old call since `since`, of any kind, oldest first, after `after` (created_at,
    id): the order the rows are stored in, so a page reads little more than itself. Only the
    `_SEARCHED` columns are set, or `_SEARCHED_WITH_TEXT`."""
    where, params = [], {}
    if after is not None:
        since = max(since, after[0])
        where.append("(created_at, id) > ({at:DateTime64(6, 'UTC')}, {after_id:Int64})")
        params.update(at=after[0], after_id=after[1])
    return await _read(scope, line, where, params, order="created_at, id", limit=limit, since=since,
                       columns=_SEARCHED_WITH_TEXT if request_text and get_settings().old_calls_request_text else _SEARCHED)


async def kept_as_objects(scope: Scope, line: datetime, *, since: datetime, until: datetime, limit: int) -> set[str]:
    """The references of up to `limit` old calls from `since` to `until` whose row says that they are kept
    as one object each. Only where the table has `request_text`. A removal is not applied."""
    rows = await _select(scope, min(line, until), ["call_ref"], ["request_text IS NOT NULL", "call_ref != ''"], {},
                         tail="GROUP BY call_ref", limit=limit, since=since)
    return {ref for ref, in rows}


async def by_id(scope: Scope, line: datetime, call_id: int, *, request_text: bool = False,
                session_factory: Callable | None = None) -> CallRecord | None:
    return next(iter(await _read(scope, line, ["id = {id:Int64}"], {"id": call_id}, order="id", limit=1,
                                      columns=_columns(request_text), session_factory=session_factory)), None)


async def by_ref(scope: Scope, line: datetime, call_ref: str, *, request_text: bool = False) -> CallRecord | None:
    """The call with this reference. Looked for near its ledger entry first, which reads a few days
    instead of the team's history, then everywhere: the entry can be missing, and a settlement can
    come any time after its call."""
    possible = await _can_be_old(scope, line, [call_ref])
    if call_ref not in possible:
        return None
    entry = possible[call_ref]
    windows: list[tuple[datetime | None, datetime]] = [(None, line)]
    if entry is not None and entry - _NEAR_LEDGER < line:
        windows.insert(0, (entry - _NEAR_LEDGER, min(line, entry + _NEAR_LEDGER)))
    for since, until in windows:
        if found := await _read(scope, until, ["call_ref = {ref:String}"], {"ref": call_ref},
                                order="id", limit=1, since=since, columns=_columns(request_text)):
            return found[0]
    return None


async def by_refs(scope: Scope, line: datetime, call_refs: list[str], *,
                  request_text: bool = False) -> list[CallRecord]:
    """Every old call with one of these references, by id. More than one row can have the same: an
    overflow answer and its direct attempt.

    Looked for near their ledger entries first and then everywhere, as `by_ref` does. A row at the
    very edge of its window is looked for again: the other row of its reference can be outside."""
    possible = await _can_be_old(scope, line, call_refs)
    entries = {ref: entry for ref, entry in possible.items() if entry is not None and entry - _NEAR_LEDGER < line}
    found, settled = {}, set()
    for refs, windows in _near(entries):
        names, params = _refs(refs)
        for i, (since, until) in enumerate(windows):
            params |= {f"since{i}": since, f"until{i}": until}
        near = " OR ".join(f"created_at BETWEEN {{since{i}:DateTime64(6, 'UTC')}} AND {{until{i}:DateTime64(6, 'UTC')}}"
                           for i in range(len(windows)))
        for call in await _read_whole(scope, line, [f"call_ref IN ({names})", near], params, since=windows[0][0],
                                      columns=_columns(request_text)):
            found[call.id] = call
            if abs(call.created_at - entries[call.call_ref]) <= _NEAR_LEDGER - audit.CHILD_ROWS_MAX:
                settled.add(call.call_ref)
    rest = [ref for ref in possible if ref not in settled]
    for start in range(0, len(rest), _REFS):
        names, params = _refs(rest[start:start + _REFS])
        found |= {c.id: c for c in await _read_whole(scope, line, [f"call_ref IN ({names})"], params,
                                                      columns=_columns(request_text))}
    return [found[call_id] for call_id in sorted(found)]


def _near(entries: dict[str, datetime]) -> Iterator[tuple[list[str], list[tuple[datetime, datetime]]]]:
    """What each query looks for near the ledger entries: some of the references, by time, and their
    windows, with those that meet made one."""
    refs: list[str] = []
    windows: list[tuple[datetime, datetime]] = []
    for ref in sorted(entries, key=entries.__getitem__):
        since, until = entries[ref] - _NEAR_LEDGER, entries[ref] + _NEAR_LEDGER
        meets = bool(windows) and since <= windows[-1][1]
        wider = [*windows[:-1], (windows[-1][0], until)] if meets else [*windows, (since, until)]
        if len(refs) == _REFS or refs and sum((b - a for a, b in wider), timedelta(0)) > _NEAR_AT_ONCE:
            yield refs, windows
            refs, wider = [], [(since, until)]
        refs.append(ref)
        windows = wider
    if refs:
        yield refs, windows


async def on_file(scope: Scope, line: datetime, call_refs: list[str]) -> set[str]:
    """Which of these references name an old call."""
    possible = await _can_be_old(scope, line, call_refs)
    if not possible:
        return set()
    names, params = _refs(possible)
    # A reference can name more than one row (an overflow answer and its direct attempt).
    rows = await _select(scope, line, ["call_ref"], [f"call_ref IN ({names})"], params,
                         tail="GROUP BY call_ref", limit=len(params))
    return {ref for ref, in rows}


def _refs(call_refs: Iterable[str]) -> tuple[str, dict[str, str]]:
    params = {f"ref{i}": ref for i, ref in enumerate(call_refs)}
    return ", ".join(f"{{{name}:String}}" for name in params), params


async def _can_be_old(scope: Scope, line: datetime, call_refs: list[str]) -> dict[str, datetime | None]:
    """Those of these references that can name an old call, each with its first ledger entry's time.

    Not one of a sponsored call, which is kept nowhere, and not one with a reserve from the line on:
    that is written before its call's own row, so the row is not old. It says nothing of whether
    the row exists. '' stands for no reference there."""
    refs = {ref for ref in call_refs if ref and not is_sponsored_call_id(ref)}
    if not refs:
        return {}
    async with session_maker() as db:
        entries = {ref: (first, reserved) for ref, first, reserved in (await db.execute(
            select(LedgerEntry.call_id, func.min(LedgerEntry.created_at),
                   func.min(case((LedgerEntry.kind == "reserve", LedgerEntry.created_at))))
            .where(LedgerEntry.org_id == scope.org_id, LedgerEntry.call_id.in_(refs))
            .group_by(LedgerEntry.call_id))).all()}
    return {ref: first for ref in refs
            for first, reserved in [entries.get(ref, (None, None))] if reserved is None or reserved < line}


async def children(scope: Scope, line: datetime, parent: CallRecord, since: datetime,
                   margin: timedelta = timedelta(0), *, request_text: bool = False) -> list[CallRecord]:
    """The old children of a routed call, by id: the attempts and polls whose reference extends its.
    With `margin`, also one whose row was written that long after the parent's."""
    if not parent.call_ref:
        return []
    return await _read_whole(scope, line, ["startsWith(call_ref, {prefix:String})",
                                           "created_at <= {until:DateTime64(6, 'UTC')}"],
                             {"prefix": f"{parent.call_ref}:", "until": parent.created_at + margin},
                             since=max(since, parent.created_at - audit.CHILD_ROWS_MAX),
                             columns=_columns(request_text))


async def upstream_by_day(scope: Scope, line: datetime, *, since: datetime, api_key_id: int | None,
                          through_id: int | None) -> tuple[list[tuple[date, str | None, str | None, int]], int]:
    """How many calls reached a provider, as `(UTC day, provider, endpoint_id, calls)`, among those with an id
    up to `through_id` (None: all), and the highest id of the calls counted."""
    where, params = ["refused_by IS NULL"], {}
    if through_id is not None:
        where.append("id <= {through_id:Int64}")
        params["through_id"] = through_id
    rows = await _select(scope, line, ["toString(toDate(created_at)) AS day", "provider", "endpoint_id", "count()", "max(id)"],
                         where, params, tail="GROUP BY day, provider, endpoint_id", limit=_MAX_GROUPS + 1,
                         since=since, api_key_id=api_key_id)
    if len(rows) > _MAX_GROUPS:
        raise OldCallsUnavailable
    return ([(date.fromisoformat(day), provider, endpoint_id, int(calls)) for day, provider, endpoint_id, calls, _ in rows],
            max((int(row[-1]) for row in rows), default=0))


async def _read_whole(scope: Scope, line: datetime, where: list[str], params: dict, *,
                      since: datetime | None = None,
                      columns: tuple[str, ...] = COLUMNS) -> list[CallRecord]:
    found = await _read(scope, line, where, params, order="id", limit=_MAX_WHOLE + 1, since=since, columns=columns)
    if len(found) > _MAX_WHOLE:
        raise OldCallsUnavailable
    return found


async def _read(scope: Scope, line: datetime, where: list[str], params: dict, *, order: str, limit: int,
                since: datetime | None = None, api_key_id: int | None = None,
                columns: tuple[str, ...] = COLUMNS, session_factory: Callable | None = None) -> list[CallRecord]:
    rows = await _select(scope, line, list(columns), where, params, tail=f"ORDER BY {order}", limit=limit,
                         since=since, api_key_id=api_key_id)
    calls = [_call(row, columns) for row in rows]
    if any(call.org_id != scope.org_id for call in calls):
        raise RuntimeError("old calls of another team were read")
    await _apply_removals(scope.org_id, calls, session_factory or session_maker)
    return calls


async def _select(scope: Scope, line: datetime, columns: list[str], where: list[str], params: dict, *,
                  tail: str, limit: int, since: datetime | None = None,
                  api_key_id: int | None = None) -> list[list]:
    """The one statement every read is made of: the team, its time, the pins and the end user first.

    `FINAL` keeps the newest copy of a call that is stored more than once."""
    since = max(since or scope.team_since, scope.team_since)
    if since >= line:
        return []
    scoped = ["org_id = {org_id:Int32}", "created_at < {line:DateTime64(6, 'UTC')}",
              "created_at >= {since:DateTime64(6, 'UTC')}"]
    values = {"org_id": scope.org_id, "line": line, "since": since}
    for i, (key, value) in enumerate((scope.pinned_tags or {}).items()):
        # A missing tag reads as '' there, so the type is asked too: a missing tag matches no pin.
        scoped.append(f"JSONType(tags, {{pin_key{i}:String}}) = 'String' AND "
                      f"JSONExtractString(tags, {{pin_key{i}:String}}) = {{pin_value{i}:String}}")
        values |= {f"pin_key{i}": key, f"pin_value{i}": value}
    if scope.end_user is not None:
        async with session_maker() as db:
            end_user_id = await end_users.internal_id(db, scope.org_id, scope.end_user)
        if end_user_id is None:
            return []
        scoped.append("end_user_id = {end_user_id:Int32}")
        values["end_user_id"] = end_user_id
    if api_key_id is not None:
        scoped.append("api_key_id = {api_key_id:Int32}")
        values["api_key_id"] = api_key_id
    sql = (f"SELECT {', '.join(columns)} FROM callrecord FINAL "
           f"WHERE {' AND '.join(f'({part})' for part in [*scoped, *where])} {tail} LIMIT {limit:d}")
    try:
        async with _place(scope.org_id) as left_s:
            return await clickhouse.query(sql, values | params, max_rows=limit, timeout_s=left_s)
    except clickhouse.ClickHouseUnavailable:
        raise OldCallsUnavailable from None


@contextlib.asynccontextmanager
async def _place(org_id: int) -> AsyncIterator[float]:
    """One of the team's places, given in the order they were asked for. Yields what the wait left of
    the read's time."""
    team = _teams.setdefault(org_id, _Team())
    if team.reads >= _PER_TEAM + _WAITING_PER_TEAM:
        raise _refused("too_many_waiting")
    team.reads += 1
    asked = time.monotonic()
    try:
        try:
            async with asyncio.timeout(clickhouse.TIMEOUT_S * _WAIT_SHARE):
                await team.places.acquire()
        except TimeoutError:
            raise _refused("waited_too_long") from None
        try:
            yield clickhouse.TIMEOUT_S - (time.monotonic() - asked)
        finally:
            team.places.release()
    finally:
        team.reads -= 1
        if not team.reads:
            del _teams[org_id]


def _refused(reason: str) -> OldCallsUnavailable:
    """The team's limit, not ClickHouse, ended a read: its own log line, without the team."""
    now = time.monotonic()
    last, held = _refused_logged.get(reason, (None, 0))
    if last is None or now - last >= _REFUSED_LOG_EVERY_S:
        log.warning("event=old_calls_team_limit reason=%s suppressed=%d", reason, held)
        _refused_logged[reason] = (now, 0)
    else:
        _refused_logged[reason] = (last, held + 1)
    return OldCallsUnavailable()


def _call(row: list, columns: tuple[str, ...]) -> CallRecord:
    values = dict(zip(columns, row, strict=True))
    values["created_at"] = datetime.fromisoformat(values["created_at"])
    if values.get("tags") is not None:
        values["tags"] = json.loads(values["tags"])
    return CallRecord(**values)


async def _apply_removals(org_id: int, calls: list[CallRecord], session_factory: Callable) -> None:
    """An erasure reaches ClickHouse later than it is recorded here, so it is applied to what was
    read. The row of a deleted team is left out: its id can be another team's now, whose reads
    begin after it (`Scope.team_since`). Only a call kept as an object goes with a call it was made for: the
    hashes of any other lead to what is still stored of it."""
    refs = {call.call_ref for call in calls if call.call_ref}
    if not refs:
        return
    async with session_factory() as db:
        removed = await call_removals.of_calls(db, {org_id}, refs) | await call_removals.removed(
            db, {(org_id, call.call_ref) for call in calls if call.call_ref and call.request_text is not None})
    for call in calls:
        if (org_id, call.call_ref) in removed:
            call_removals.erase_from(call, trim=removed[org_id, call.call_ref])
