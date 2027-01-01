"""Compare old calls in this database with ClickHouse while both have them
(`treg-worker admin old-calls-check`, docs/context/architecture/old-calls.md)."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import case, func, literal_column
from sqlalchemy.orm import load_only
from sqlmodel import select

from ..config import get_settings
from ..infra.db import read_session_maker
from ..models import CallRecord, Org
from . import old_calls
from .old_calls import COLUMNS, OldCallsUnavailable, Scope

_WRITTEN_LATE = timedelta(hours=1)   # more than a row waits between its `created_at` and its id
_SINGLE_CALLS = 3   # looked up by id and by reference, per team


async def _ours(scope: Scope, line: datetime, limit: int, *, by_time: bool) -> list[CallRecord]:
    rank = case((CallRecord.kind == "local_run", 1), else_=2)
    kept = [CallRecord.kind != "async_poll"]
    if by_time:
        kept.append((CallRecord.kind != "local_run") | (CallRecord.method == "GRANT"))
    old = [CallRecord.org_id == scope.org_id, CallRecord.created_at < line, *kept]
    since = scope.team_since
    async with read_session_maker() as db:
        if not by_time:
            # The newest ids are among the newest times, give or take how late a row was written, and
            # those are found on (org_id, created_at). `id + 0`: a bare `id` order is planned as a walk
            # of the primary key back over every team's newer calls.
            newest = (await db.execute(
                select(CallRecord.created_at).where(CallRecord.created_at >= since, *old)
                .order_by(CallRecord.created_at.desc()).offset(limit - 1).limit(1))).scalar()
            since = max(since, newest - _WRITTEN_LATE) if newest else since
        order = ((CallRecord.created_at.desc(), rank.desc(), CallRecord.id.desc()) if by_time
                 else ((CallRecord.id + literal_column("0")).desc(),))
        return list((await db.execute(
            select(CallRecord).options(load_only(*(getattr(CallRecord, c) for c in COLUMNS)))
            .where(CallRecord.created_at >= since, *old)
            .order_by(*order).limit(limit))).scalars())


async def _requests(calls: list[CallRecord]) -> dict[int, str | None]:
    async with read_session_maker() as db:
        rows = await db.execute(select(CallRecord.id, CallRecord.request_text).where(
            CallRecord.id.in_([call.id for call in calls]), CallRecord.created_at.in_([call.created_at for call in calls])))
        return {call_id: asked for call_id, asked in rows}


async def check(*, orgs: list[int], teams: int, limit: int) -> dict:
    """The newest `limit` old calls of `orgs`, or of `teams` random teams, in both list orders, and a
    few of them one by one. Counts only: no value of a call is in the result."""
    line = old_calls.line()
    if line is None:
        raise ValueError("no ClickHouse is configured")
    which = select(Org).where(Org.id.in_(orgs)) if orgs else select(Org).order_by(func.random()).limit(teams)
    async with read_session_maker() as db:
        checked = list((await db.execute(which)).scalars())
    out = Counter(teams=len(checked), before_team=0, calls=0, missing=0, unexpected=0, out_of_order=0, unavailable=0)
    fields = Counter()

    def compare(ours: list[CallRecord], theirs: list[CallRecord]) -> None:
        there = {c.id: c for c in theirs}
        out["calls"] += len(ours)
        out["missing"] += sum(c.id not in there for c in ours)
        out["unexpected"] += len(there.keys() - {c.id for c in ours})
        both = [c for c in ours if c.id in there]
        out["out_of_order"] += [c.id for c in both] != [c.id for c in theirs if c.id in {b.id for b in both}]
        fields.update(name for c in both for name in COLUMNS if getattr(c, name) != getattr(there[c.id], name))

    for org in checked:
        scope = Scope(org.id, org.created_at, None, None)
        if not org.demo:   # made with sample calls dated before it
            async with read_session_maker() as db:   # a call no reader finds once it is old
                out["before_team"] += (await db.execute(select(CallRecord.id).where(
                    CallRecord.org_id == org.id, CallRecord.created_at < org.created_at).limit(1))).first() is not None
        try:
            by_id = await _ours(scope, line, limit, by_time=False)
            compare(by_id, await old_calls.newest_by_id(scope, line, limit=limit))
            compare(await _ours(scope, line, limit, by_time=True),
                    await old_calls.newest_by_time(scope, line, limit=limit))
            asked = await _requests(by_id[:_SINGLE_CALLS]) if get_settings().old_calls_request_text else {}
            for call in by_id[:_SINGLE_CALLS]:
                there = await old_calls.by_id(scope, line, call.id, request_text=True)
                compare([call], [there] if there else [])
                if there and call.id in asked and asked[call.id] != there.request_text:
                    fields["request_text"] += 1
                # Several rows can share a reference: that one of them is found is all there is to compare.
                if call.call_ref and await old_calls.by_ref(scope, line, call.call_ref) is None:
                    out["missing"] += 1
        except OldCallsUnavailable:
            out["unavailable"] += 1
    return {**out, "different_fields": dict(fields)}
