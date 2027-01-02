"""Erase the personal data stored for specific calls of one team, keeping the account and billing.

docs/context/architecture/archive.md, "Erasing specific call data". `find_calls` lists the team's
calls whose stored request carries given values; `dry_run` counts what erasing calls would remove
and returns a fingerprint; `execute` re-plans, requires the same fingerprint, then deletes.

Archive objects before rows, in separate sessions, as `archive_erasure` does: no session is open while
object storage is called (AGENTS.md, non-negotiable 3), and a row that outlives a failed object
delete is what makes a retry possible. Only a body no other key's snapshot points at is deleted
(`archive_bodies_only_under`). The row rules live with their writers: archive rows in
`governance.teams`, reviews, marks and comparisons in `domain/feedback`, replays in
`call/idempotency`, the call row's evidence and archive pointers in `evidence_retention`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import partial
from urllib.parse import quote, quote_plus

from sqlalchemy import column, func, or_, select, table, text

from .. import archive, archive_bodies, audit
from ..config import get_settings
from ..domain.feedback import comparisons, marks, reviews
from ..domain.governance import call_object_jobs, call_removals
from ..domain.governance.teams import (
    CALL_RECORD_COPIES, ErasedArchive, finish_archive_erasure,
    archive_bodies_only_under, archive_keys_of_questions, archive_snapshots_under,
    call_record_copies, erase_archive_keys, erase_org_archive_marks_on, still_unshared,
)
from ..infra import object_store, team_guard
from ..infra.db import session_maker
from ..models import ArchiveKey, ArchiveSnapshot, AsyncTaskRecord, CallComparison, CallRecord, IdempotentCall, Org
from ..timeutil import utcnow_naive
from . import asynctasks, call_objects, call_record_partitions, evidence_retention, media, old_calls
from .call import idempotency

_log = logging.getLogger("treg.call_data_erasure")

_STATEMENT_TIMEOUT_MS = 30_000
_FIND_PAGE = 2000
# Between pages, so a large team's search never runs back to back against the primary.
_FIND_PAUSE_S = 0.2
FIND_MAX_DAYS = 400
_FIND_OLD_PAGE = 10_000
_FIND_OBJECTS_AT_ONCE = 4
# Many reads meet a busy moment sooner or later, and starting over would cost more than waiting.
_OLD_TRIES = 3
OLD_CALLS_UNREADABLE = ("the older call records in ClickHouse could not be read, so this would miss calls; "
                        "nothing was erased, run it again")
OBJECTS_UNREADABLE = ("object storage could not be read, so this would miss calls; nothing was erased, run it again")
OLD_CALLS_NOT_SEARCHED = (
    "callrecord_legacy holds older calls than callrecord does, and no ClickHouse is configured here, so this would "
    "miss calls; nothing was erased, run it with the web service's TREG_OLD_CALLS_URL, TREG_OLD_CALLS_USER, "
    "TREG_OLD_CALLS_PASSWORD and TREG_OLD_CALLS_AFTER_DAYS; where there is no ClickHouse, drop callrecord_legacy "
    "once it is no longer needed")
WEEK_HALF_DROPPED = ("a week of callrecord is being dropped, so this would miss calls; nothing was erased, run it again "
                     "in some minutes. `treg-worker usage rollup` finishes the drop, and logs why when it cannot")


@dataclass
class Plan:
    """What erasing the named calls, reviews and marks of one team would remove."""

    org_id: int
    call_ids: list[str]
    review_ids: list[int]
    mark_ids: list[int]
    call_refs: list[str] = field(default_factory=list)
    parent_call_refs: list[str] = field(default_factory=list)
    parent_answer_refs: list[str] = field(default_factory=list)
    child_call_refs: list[str] = field(default_factory=list)
    calls_with_error_evidence: int = 0
    reviews: list[int] = field(default_factory=list)
    marks: list[int] = field(default_factory=list)
    comparisons: int = 0
    replays: int = 0
    async_requests: list[str] = field(default_factory=list)
    archive_key_ids: list[int] = field(default_factory=list)
    archive_keys_shared: int = 0
    archive_keys_kept_for_other_calls: int = 0
    other_calls_on_archive_keys: list[str] = field(default_factory=list)
    calls_to_name_too: list[str] = field(default_factory=list)
    archive_snapshots: int = 0
    archive_marks: list[str] = field(default_factory=list)
    archive_objects: list[str] = field(default_factory=list)
    # The calls that are, or may be, kept as one object each.
    call_objects: list[str] = field(default_factory=list)
    # When each named call was made, by whatever knows it. Not in the output.
    made_at: dict[str, datetime] = field(default_factory=dict)
    fingerprint: str = ""
    errors: list[str] = field(default_factory=list)
    # Of the calls that lose what is stored of them, those ClickHouse has. None without one.
    old_call_refs: list[str] | None = None

    def to_json(self) -> dict:
        out = asdict(self)
        del out["made_at"]
        if self.old_call_refs is None:
            del out["old_call_refs"]
        out["calls_found"] = len(self.call_refs)
        out["archive_keys_found"] = len(self.archive_key_ids)
        out["archive_marks"] = len(self.archive_marks)
        out["async_requests"] = len(self.async_requests)
        return out


@dataclass
class ExecuteResult:
    """What an execute run erased."""

    org_id: int
    calls_scrubbed: int = 0
    calls_unlinked: int = 0
    calls_trimmed: int = 0
    async_requests_erased: int = 0
    reviews_deleted: int = 0
    marks_deleted: int = 0
    comparisons_deleted: int = 0
    replays_erased: int = 0
    replays_lost: list[str] = field(default_factory=list)
    archive_keys_deleted: int = 0
    archive_keys_shared_kept: int = 0
    archive_marks_deleted: int = 0
    archive_objects_deleted: int = 0
    # Asked for, not done: `treg-worker archive call-objects` deletes them and says what is still open.
    call_object_deletes_open: int = 0
    errors: list[str] = field(default_factory=list)
    # Listed in `callrecordremoval` for ClickHouse; the counts above are this database's rows.
    old_calls_listed: int | None = None

    def to_json(self) -> dict:
        out = asdict(self)
        if self.old_calls_listed is None:
            del out["old_calls_listed"]
        return out


def _fingerprint(plan: Plan) -> str:
    """Everything the execute would touch, so a changed target needs a new dry run. Not which side
    has a call: that changes by itself at midnight, and what is known of its object with it."""
    data = {k: v for k, v in plan.to_json().items()
            if k not in ("fingerprint", "errors", "old_call_refs", "call_objects")}
    data["archive_marks"] = plan.archive_marks
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


async def _bounded(db) -> None:
    """Cap every statement on Postgres, so a large team's plan fails loud instead of holding a
    snapshot open for minutes."""
    if db.bind.dialect.name == "postgresql":
        await db.execute(text(f"SET LOCAL statement_timeout = {_STATEMENT_TIMEOUT_MS}"))


async def _half_dropped(db) -> list[str]:
    """The error to answer with while a week is neither in `callrecord` nor gone. Ask after reading: a week that
    is gone by then had nothing left to erase."""
    return [WEEK_HALF_DROPPED] if set(await call_record_copies(db)) - set(CALL_RECORD_COPIES) else []


async def _replaced_table(db):
    """The table that `callrecord` replaced, while there is one (`call_record_partitions.LEGACY`)."""
    if call_record_partitions.LEGACY not in await call_record_copies(db):
        return None
    return table(call_record_partitions.LEGACY, *(column(c) for c in (
        "id", "org_id", "call_ref", "created_at", "error_request", "error_response")))


async def _misses_old_calls(db) -> bool:
    """Without ClickHouse: whether the table that `callrecord` replaced has calls from before its first.

    `callrecord` is read first: its lock keeps the two from trading names until the session ends."""
    if old_calls.line() is not None:
        return False
    first = (await db.execute(select(func.min(CallRecord.id)))).scalar()
    if (replaced := await _replaced_table(db)) is None:
        return False
    before = (await db.execute(select(func.min(replaced.c.id)))).scalar()
    return before is not None and (first is None or before < first)


async def _without_a_row(org_id: int, call_ids: list[str], old: Sequence[CallRecord],
                         session_factory) -> dict[str, datetime]:
    """Those of the named calls that have no row and no task but a call object, and when each began. `old`
    is what ClickHouse has: storage is asked about a call only when nothing else knows it. No
    connection may be held meanwhile. Raises `call_objects.Unreachable`."""
    refs = {ref for ref in call_ids if not re.fullmatch(r"\d+", ref) and _can_name_an_object(ref)}
    refs -= {call.call_ref for call in old}
    async with session_factory() as db:
        await _bounded(db)
        for name in (CallRecord.call_ref, AsyncTaskRecord.call_id):
            refs -= set((await db.execute(select(name).where(name.in_(refs)))).scalars())
    found = {ref: await call_objects.began(org_id, ref, session_factory=session_factory) for ref in sorted(refs)}
    return {ref: at for ref, at in found.items() if at is not None}


def _can_name_an_object(call_ref: str) -> bool:
    try:
        return bool(object_store.call_name(1, call_ref))
    except ValueError:
        return False


async def _kept_as_objects(db, org_id: int, refs: set[str], rows_there: set[str], in_objects: set[str]) -> list[str]:
    """Which of these calls to delete an object of: those whose row says so, those in the queue, and,
    where there is a bucket, those whose row does not say (it was shed, or read without its
    `request_text`)."""
    wanted = refs & in_objects | await call_object_jobs.with_work(db, org_id, refs)
    if call_objects.store() is not None:
        wanted |= refs - rows_there
    return sorted(ref for ref in wanted if _can_name_an_object(ref))


async def _old_calls_around(org_id: int, call_ids: list[str], shed: dict[str, datetime],
                            session_factory) -> list[CallRecord] | None:
    """What ClickHouse has of the named calls, the calls they were made for and the children of
    both; None when none is configured. Raises `OldCallsUnavailable` once a read failed each time.

    Read before the plan's own session, since no connection may be held meanwhile. The plan adds
    these rows to what it finds in this database, which can still have the same ones: only here is
    their error evidence, and a call must be found while either side has it."""
    line = old_calls.line()
    if line is None:
        return None
    ids = [int(c) for c in call_ids if re.fullmatch(r"\d+", c)]
    refs = {c for c in call_ids if not re.fullmatch(r"\d+", c)}
    async with session_factory() as db:
        await _bounded(db)
        team_since = (await db.execute(select(Org.created_at).where(Org.id == org_id))).scalar()
        named = dict((await db.execute(select(CallRecord.id, CallRecord.call_ref).where(
            CallRecord.org_id == org_id, CallRecord.id.in_(ids)))).all()) if ids else {}
    if team_since is None:
        return []
    scope = old_calls.Scope(org_id, team_since, None, None)
    found: dict[int, CallRecord] = {}
    for call_id in ids:
        if call_id not in named and (call := await patiently(partial(old_calls.by_id, scope, line, call_id, request_text=True))):
            found[call.id], named[call.id] = call, call.call_ref
    refs |= {ref for ref in named.values() if ref}
    calls, at = await _old_family(scope, line, sorted(refs), session_factory, made_at=shed)
    for call in calls + (await _old_family(scope, line, sorted(call_removals.ancestors(refs)), session_factory, at))[0]:
        found[call.id] = call
    return list(found.values())


def _near_children(refs: Iterable[str], at: dict[str, datetime]) -> dict[str, datetime]:
    """A time for each of these calls whose row was shed: that of a call made on its behalf."""
    return {ref: max(times) for ref in refs
            if (times := [t for child, t in at.items() if child.startswith(f"{ref}:")])}


async def _old_family(scope: old_calls.Scope, line, refs: list[str], session_factory,
                      children_at: dict[str, datetime] | None = None,
                      made_at: dict[str, datetime] | None = None) -> tuple[list[CallRecord], dict[str, datetime]]:
    """The old rows of these calls and of their children, which can be old when the call is not; and
    when each of the calls was made. `made_at` says it of some that have no row, `children_at` of
    calls made on behalf of these."""
    if not refs:
        return [], {}
    async with session_factory() as db:
        await _bounded(db)
        at = dict((await db.execute(select(CallRecord.call_ref, func.max(CallRecord.created_at)).where(
            CallRecord.org_id == scope.org_id, CallRecord.call_ref.in_(refs))
            .group_by(CallRecord.call_ref))).all())
        guess = _near_children(refs, children_at or {}) | (made_at or {}) | await _submitted_at(db, scope.org_id, refs)
    # All of a run that ended this long after the line is in this database.
    refs = [ref for ref in refs if ref not in at or at[ref] < line + audit.CHILD_ROWS_MAX]
    found = await patiently(partial(old_calls.by_refs, scope, line, refs, request_text=True))
    for call in found:
        at[call.call_ref] = max(at.get(call.call_ref, call.created_at), call.created_at)
    at = guess | at
    for ref in refs:
        if ref in at:
            found += await patiently(partial(
                old_calls.children, scope, line, CallRecord(call_ref=ref, created_at=at[ref]),
                at[ref] - audit.CHILD_ROWS_MAX, audit.CHILD_ROWS_MAX, request_text=True))
    return found, at


async def _submitted_at(db, org_id: int, refs: Iterable[str]) -> dict[str, datetime]:
    """When those of these calls that are async submissions were made, for one whose row was shed."""
    return dict((await db.execute(select(AsyncTaskRecord.call_id, AsyncTaskRecord.created_at).where(
        AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.call_id.in_(sorted(refs))))).all())


async def _say_how_kept(db, old: Sequence[CallRecord]) -> None:
    """A copy read without `request_text` cannot say that its call is kept as an object, and its hashes would
    then lead to another call's answer. The row here can, while there is one."""
    ids = [call.id for call in old if call.request_text is None]
    if ids:
        in_objects = set((await db.execute(select(CallRecord.id).where(
            CallRecord.id.in_(ids), CallRecord.request_text.is_not(None)))).scalars())
        for call in old:
            if call.id in in_objects:
                call.request_text = ""


async def _resolve(db, org_id: int, call_ids: list[str], old: Sequence[CallRecord],
                   shed: dict[str, datetime]) -> tuple[list[str], list[str]]:
    """Call identifiers (hex `call_ref`, with or without a `:r1` suffix, or a numeric
    `callrecord.id`) -> (call refs of this team, errors). Another team's call is an error. An
    async call whose audit row was shed is found by its durable task, and any by its call object
    (`shed`, what `_without_a_row` found). `old`, here and below, is
    what `_old_calls_around` read."""
    refs: list[str] = []
    errors: list[str] = []
    for call_id in call_ids:
        numeric = re.fullmatch(r"\d+", call_id)
        if numeric:
            where = CallRecord.id == int(call_id)
        else:
            where = CallRecord.call_ref == call_id
        rows = (await db.execute(select(CallRecord.call_ref, CallRecord.org_id).where(where))).all()
        rows += [(c.call_ref, c.org_id) for c in old
                 if (c.id == int(call_id) if numeric else c.call_ref == call_id)]
        if not rows and not numeric:
            rows = (await db.execute(select(AsyncTaskRecord.call_id, AsyncTaskRecord.org_id)
                                     .where(AsyncTaskRecord.call_id == call_id))).all()
        if not rows and call_id in shed:
            rows = [(call_id, org_id)]
        if not rows:
            errors.append(f"call {call_id}: not found")
        elif any(org != org_id for _, org in rows):
            errors.append(f"call {call_id}: belongs to another team")
        elif any(not ref for ref, _ in rows):
            # Rows without a call ref (local runs) share the empty ref: erasing by it would reach
            # every such row of the team.
            errors.append(f"call {call_id}: has no call ref, so it cannot be erased by ref")
        else:
            refs.extend(ref for ref in dict.fromkeys(ref for ref, _ in rows) if ref not in refs)
    return refs, errors


async def _parents(db, org_id: int, refs: list[str], old: Sequence[CallRecord]) -> list[str]:
    """The calls `refs` were made on behalf of (`a` and `a:r0` for `a:r0:p1`): a routed parent
    keeps its own replay of the child's answer."""
    wanted = sorted(call_removals.ancestors(refs) - set(refs))
    if not wanted:
        return []
    audited = (await db.execute(select(CallRecord.call_ref).where(
        CallRecord.org_id == org_id, CallRecord.call_ref.in_(wanted)))).scalars().all()
    replayed = (await db.execute(select(IdempotentCall.call_ref).where(
        IdempotentCall.org_id == org_id, IdempotentCall.call_ref.in_(wanted)))).scalars().all()
    return sorted(set(audited) | set(replayed) | {c.call_ref for c in old}.intersection(wanted))


async def _answering_parents(db, org_id: int, parents: list[str], answered: set[str],
                             old: Sequence[CallRecord]) -> list[str]:
    """The `parents` whose stored answer is one of the `answered` calls' answer: a routed parent
    names the child whose body its caller received (`served_call_ref`)."""
    if not parents:
        return []
    served = {c.call_ref: c.served_call_ref for c in old if c.call_ref in parents and c.served_call_ref}
    served |= dict((await db.execute(select(CallRecord.call_ref, CallRecord.served_call_ref).where(
        CallRecord.org_id == org_id, CallRecord.call_ref.in_(parents),
        CallRecord.served_call_ref.is_not(None)))).all())
    found: set[str] = set()
    while True:
        more = {p for p, child in served.items() if child in answered | found} - found
        if not more:
            return sorted(found)
        found |= more


async def _made_at(db, org_id: int, refs: list[str], old: Sequence[CallRecord]) -> dict[str, datetime]:
    """When each of these calls was made, for those with a row or a durable task."""
    at = dict((await db.execute(select(CallRecord.call_ref, func.max(CallRecord.created_at)).where(
        CallRecord.org_id == org_id, CallRecord.call_ref.in_(refs)).group_by(CallRecord.call_ref))).all())
    for c in old:
        if c.call_ref in refs:
            at[c.call_ref] = max(at.get(c.call_ref, c.created_at), c.created_at)
    return await _submitted_at(db, org_id, refs) | at


async def _children(db, org_id: int, at: dict[str, datetime], old: Sequence[CallRecord]) -> list[str]:
    """The team's calls made on behalf of those in `at`, made at these times (routed attempts `:r{n}`, hub steps `:s{n}`,
    polls): each holds its own archive answer and evidence. One whose row was shed is found by its
    durable task."""
    found: list[str] = []
    for ref, made in at.items():
        # A prefix match cannot use the call_ref index, so the read is bounded by time. Most children
        # are written before their parent's row, but an own-key fallback and the polls of an async
        # submission start after it and can each take a whole upstream timeout.
        for name, table_ in ((CallRecord.call_ref, CallRecord), (AsyncTaskRecord.call_id, AsyncTaskRecord)):
            rows = await db.execute(select(name).where(
                table_.org_id == org_id,
                table_.created_at >= made - audit.CHILD_ROWS_MAX,
                table_.created_at <= made + audit.CHILD_ROWS_MAX,
                name.startswith(f"{ref}:", autoescape=True)))
            found.extend(r[0] for r in rows if r[0] not in at and r[0] not in found)
        found.extend({c.call_ref for c in old if c.call_ref.startswith(f"{ref}:")
                      and abs(c.created_at - made) <= audit.CHILD_ROWS_MAX}
                     .difference(at, found))
    return sorted(found)


async def _other_users_of_keys(db, org_id: int, key_hashes: set[str], rows_kept: list[str],
                               replays_kept: list[str],
                               old: Sequence[CallRecord]) -> list[tuple[str, str]]:
    """(call ref, key hash) for each call left in place whose row or replay still points at one
    of `key_hashes`."""
    if not key_hashes or not rows_kept:
        return []
    on_rows = (await db.execute(select(CallRecord.call_ref, CallRecord.archive_key_hash).where(
        CallRecord.org_id == org_id, CallRecord.call_ref.in_(rows_kept),
        CallRecord.request_text.is_(None),      # else its answer is not under that key
        CallRecord.archive_key_hash.in_(sorted(key_hashes))))).all()
    on_replays = (await db.execute(select(IdempotentCall.call_ref, IdempotentCall.archive_key_hash).where(
        IdempotentCall.org_id == org_id, IdempotentCall.call_ref.in_(replays_kept),
        IdempotentCall.status == "done",
        IdempotentCall.archive_key_hash.in_(sorted(key_hashes))))).all() if replays_kept else []
    on_old_rows = [(c.call_ref, c.archive_key_hash) for c in old
                   if c.call_ref in rows_kept and c.request_text is None and c.archive_key_hash in key_hashes]
    return sorted({(ref, h) for ref, h in [*on_rows, *on_old_rows, *on_replays]})


def _recorded_meanwhile(ref: str) -> str:
    return f"call {ref}: was recorded after the dry run; run the dry run again and erase it too"


def _name_too(ref: str) -> str:
    return (f"call {ref}: a retry of it still replays an answer this would delete; "
            "name it too, or erase once its retry window has ended")


async def _key_hashes(db, key_ids: list[int]) -> list[str]:
    return list((await db.execute(
        select(ArchiveKey.key_hash).where(ArchiveKey.id.in_(key_ids)))).scalars().all())


async def _owned(db, org_id: int, kind: str, ids: list[int], org_of) -> list[str]:
    seen = await org_of(db, ids)
    errors = []
    for i in ids:
        if i not in seen:
            errors.append(f"{kind} {i}: not found")
        elif seen[i] != org_id:
            errors.append(f"{kind} {i}: belongs to another team")
    return errors


async def _with_error_evidence(db, org_id: int, refs: list[str]) -> int:
    """How many rows of these calls still hold error evidence that is neither expired nor erased. One
    that is in both tables counts once."""
    blanked = (None, "", evidence_retention.ERROR_EVIDENCE_EXPIRED, evidence_retention.ERROR_EVIDENCE_ERASED)
    held: set[int] = set()
    for calls in (CallRecord.__table__, await _replaced_table(db)):
        if calls is not None:
            c = calls.c
            held |= {row_id for row_id, *parts in (await db.execute(
                select(c.id, c.error_request, c.error_response).where(c.org_id == org_id, c.call_ref.in_(refs)))).all()
                if any(part not in blanked for part in parts)}
    return len(held)


async def _plan(org_id: int, call_ids: list[str], review_ids: list[int], mark_ids: list[int],
                session_factory) -> Plan:
    plan = Plan(org_id=org_id, call_ids=list(call_ids), review_ids=sorted(set(review_ids)),
                mark_ids=sorted(set(mark_ids)))
    try:
        around = await _old_calls_around(org_id, call_ids, {}, session_factory)
        if (shed := await _without_a_row(org_id, call_ids, around or [], session_factory)) and around is not None:
            around = await _old_calls_around(org_id, call_ids, shed, session_factory)
    except old_calls.OldCallsUnavailable:
        plan.errors = [OLD_CALLS_UNREADABLE]
        return plan
    except call_objects.Unreachable:
        plan.errors = [OBJECTS_UNREADABLE]
        return plan
    old = around or []
    async with session_factory() as db:
        await _bounded(db)
        if await _misses_old_calls(db):
            plan.errors = [OLD_CALLS_NOT_SEARCHED]
            return plan
        await _say_how_kept(db, old)
        refs, plan.errors = await _resolve(db, org_id, call_ids, old, shed)
        plan.errors += await _owned(db, org_id, "review", plan.review_ids, reviews.org_of)
        plan.errors += await _owned(db, org_id, "mark", plan.mark_ids, marks.org_of)
        if plan.errors:
            plan.errors = await _half_dropped(db) or plan.errors
            return plan
        plan.call_refs = sorted(refs)
        # Only the named calls bring their descendants: a parent's other children are other
        # questions, with their own answers.
        at = {ref: made for ref, made in shed.items() if ref in refs} | await _made_at(db, org_id, refs, old)
        plan.made_at = at
        plan.child_call_refs = await _children(db, org_id, at, old)
        full = sorted(set(refs) | set(plan.child_call_refs))
        plan.parent_call_refs = [r for r in await _parents(db, org_id, refs, old) if r not in full]
        plan.parent_answer_refs = await _answering_parents(
            db, org_id, plan.parent_call_refs, set(full), old)
        answered = set(full) | set(plan.parent_answer_refs)
        if around is not None:
            plan.old_call_refs = sorted({c.call_ref for c in old} & answered)
        touched = sorted(set(full) | set(plan.parent_call_refs))
        # Of a parent whose row was shed too: what its other children point at has to stay.
        above = sorted(call_removals.ancestors(refs) - set(full))
        siblings = [r for r in await _children(
            db, org_id, _near_children(above, at) | await _made_at(db, org_id, above, old), old) if r not in touched]
        if full:
            rows = (await db.execute(select(
                CallRecord.call_ref, CallRecord.endpoint_id, CallRecord.error_request,
                CallRecord.error_response, CallRecord.archive_key_hash, CallRecord.request_text.is_not(None),
            ).where(CallRecord.org_id == org_id, CallRecord.call_ref.in_(touched)))).all()
            known = {ref for ref, *_ in rows}
            rows += [(c.call_ref, c.endpoint_id, None, None, c.archive_key_hash, c.request_text is not None)
                     for c in old if c.call_ref in touched]
            if get_settings().old_calls_request_text:
                known |= {c.call_ref for c in old}
            plan.call_objects = await _kept_as_objects(
                db, org_id, answered, known, {ref for ref, *_, in_object in rows if in_object})
            plan.calls_with_error_evidence = await _with_error_evidence(db, org_id, touched)
            tasks = (await db.execute(select(AsyncTaskRecord.call_id, AsyncTaskRecord.endpoint_id).where(
                AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.call_id.in_(sorted(answered))))).all()
            # An async call's terminal answer is kept under its own question, named by the call.
            asked = {(ref, endpoint_id) for ref, endpoint_id, *_ in rows if ref in answered} | set(tasks)
            terminal = {archive.cache_key("GET", endpoint_id, f"treg://asynctasks/{ref}", b"", {})
                        for ref, endpoint_id in asked if endpoint_id}
            replays = (await db.execute(select(IdempotentCall.call_ref, IdempotentCall.archive_key_hash).where(
                IdempotentCall.org_id == org_id, IdempotentCall.call_ref.in_(touched)))).all()
            plan.replays = len(replays)
            # The hash of a call kept as an object leads to other calls' copies of its question only.
            key_hashes = ({h for ref, *_, h, in_object in rows if h and ref in answered and not in_object}
                          | {h for ref, h in replays if h and ref in answered} | terminal)
            # A question that a call left in place also points at stays, with that call's answer.
            users = await _other_users_of_keys(
                db, org_id, key_hashes, siblings + [p for p in plan.parent_call_refs if p not in answered],
                siblings, old)
            kept = {h for _, h in users}
            plan.archive_keys_kept_for_other_calls = len(kept)
            plan.other_calls_on_archive_keys = sorted({ref for ref, _ in users})
            key_hashes = sorted(key_hashes - kept)
            plan.archive_key_ids, shared = await archive_keys_of_questions(db, org_id, key_hashes)
            plan.archive_keys_shared = len(shared)
            plan.archive_marks = key_hashes
            # The same question holds the same person's data, so its key is neither kept for these
            # calls nor deleted under them: the caller names them and erases them together.
            plan.calls_to_name_too = await idempotency.replaying_from(
                db, org_id, await _key_hashes(db, plan.archive_key_ids), touched)
            plan.errors += [_name_too(ref) for ref in plan.calls_to_name_too]
            plan.archive_snapshots = sum((await archive_snapshots_under(db, plan.archive_key_ids)).values())
            if archive_bodies.uses_r2():
                plan.archive_objects = sorted(await archive_bodies_only_under(db, plan.archive_key_ids))
            plan.comparisons = await comparisons.count_for_calls(db, org_id, full)
            # A task that has not finished still settles from the request it froze.
            plan.async_requests, running = await asynctasks.requests_kept_for(db, org_id, full)
            plan.errors += [f"call {ref}: its async task has not finished; erase it once it has"
                            for ref in running]
        plan.reviews = sorted(set(plan.review_ids) | set(await reviews.ids_for_calls(db, org_id, full)))
        plan.marks = sorted(set(plan.mark_ids) | set(await marks.ids_for_calls(db, org_id, full)))
        if hidden := await _half_dropped(db):
            plan.errors = hidden
            return plan
    plan.fingerprint = _fingerprint(plan)
    return plan


async def dry_run(org_id: int, call_ids: list[str], *, review_ids: list[int] | None = None,
                  mark_ids: list[int] | None = None, session_factory=session_maker) -> Plan:
    """Count what would be erased without touching anything."""
    return await _plan(org_id, call_ids, review_ids or [], mark_ids or [], session_factory)


async def _delete_objects(hashes: list[str]) -> list[str]:
    """Delete archive bodies from object storage -> the hashes that failed."""
    store = archive_bodies._store
    if store is None:
        return list(hashes)
    failed: list[str] = []
    for content_hash in hashes:
        try:
            await store.delete(content_hash)
            archive_bodies.forget(content_hash)
        except Exception as exc:  # noqa: BLE001 - every failure stops the row phase
            _log.warning("call data erasure: object %s not deleted: %s", content_hash[:12], exc)
            failed.append(content_hash)
    return failed


async def execute(org_id: int, call_ids: list[str], fingerprint: str, *,
                  review_ids: list[int] | None = None, mark_ids: list[int] | None = None,
                  session_factory=session_maker) -> ExecuteResult:
    """Erase, after a fresh plan matches `fingerprint`."""
    plan = await _plan(org_id, call_ids, review_ids or [], mark_ids or [], session_factory)
    result = ExecuteResult(org_id=org_id)
    if plan.errors:
        result.errors = plan.errors
        return result
    if plan.fingerprint != fingerprint:
        result.errors = [f"fingerprint mismatch: expected {fingerprint}, got {plan.fingerprint}; "
                         "run the dry run again"]
        return result

    if plan.archive_objects:
        failed = await _delete_objects(plan.archive_objects)
        result.archive_objects_deleted = len(plan.archive_objects) - len(failed)
        if failed:
            result.errors = [f"{len(failed)} archive object(s) could not be deleted; "
                             "no row was changed, run again to retry"]
            return result

    full = sorted(set(plan.call_refs) | set(plan.child_call_refs))
    touched = sorted(set(full) | set(plan.parent_call_refs))
    answered = sorted(set(full) | set(plan.parent_answer_refs))
    async with session_factory() as db:
        await _bounded(db)
        # Before any row is locked: a deletion of the team locks the same rows in another order.
        await team_guard.share(db, org_id, guard=team_guard.AUDIT_GUARD)
        # Every audit batch in flight ends first, and a later one sees this erasure: a call that was
        # recorded since the plan is known below. Another erasure of the team waits here, with no row locked.
        await team_guard.exclusive(db, org_id, guard=team_guard.ERASURE_GUARD)
        # Another team may have paid for a question since the plan: its key then stays. Its body
        # may already be gone, which reads back as "bytes not on file" (archive.md).
        key_ids = await still_unshared(db, org_id, plan.archive_key_ids)
        result.archive_keys_shared_kept = plan.archive_keys_shared + len(plan.archive_key_ids) - len(key_ids)
        result.archive_marks_deleted = await erase_org_archive_marks_on(db, org_id, plan.archive_marks)
        going, erased = await _key_hashes(db, key_ids), ErasedArchive()
        # Deleting an object that was never there succeeds too, so the count alone proves nothing.
        names_deleted = bool(plan.archive_objects) and not set(plan.archive_objects).isdisjoint(
            (await db.execute(select(ArchiveSnapshot.content_hash).distinct().where(
                ArchiveSnapshot.key_id.in_(plan.archive_key_ids),
                ArchiveSnapshot.body_storage.in_(("r2", "both"))))).scalars())
        result.archive_keys_deleted = await erase_archive_keys(db, key_ids, erased=erased)
        # The trim holds a key while it points a retry at it, so with the keys deleted here none can
        # be added: this sees every one the plan was too early for. If snapshots here name an object
        # that is already deleted, a rollback would bring them back, and the trim would trust those and drop more
        # retries' own copies: the erasure is finished instead, and says which retries it cost.
        late = await idempotency.replaying_from(db, org_id, going, touched)
        if late and not names_deleted:
            await db.rollback()
            return ExecuteResult(org_id=org_id, archive_objects_deleted=result.archive_objects_deleted,
                                 errors=[_name_too(ref) for ref in late])
        result.replays_lost = late
        made_at = plan.made_at | await _made_at(db, org_id, plan.call_refs, [])
        newer = sorted(set(await _children(db, org_id, made_at, []))
                       - set(full))
        if newer and not names_deleted:
            await db.rollback()
            return ExecuteResult(org_id=org_id, archive_objects_deleted=result.archive_objects_deleted,
                                 errors=[_recorded_meanwhile(ref) for ref in newer])
        result.errors = [_recorded_meanwhile(ref) for ref in newer]
        # A parent's replay and error answer wrap or quote the named call's answer; its archive
        # link goes only when its answer is a named call's answer.
        result.replays_erased, replay_objects = await idempotency.erase_replays(db, org_id, touched)
        (result.calls_scrubbed, result.calls_unlinked,
         result.calls_trimmed) = await evidence_retention.erase_for_calls(
            db, org_id, evidence=touched, unlink=answered, trim=full)
        await call_object_jobs.queue_deletes(db, org_id=org_id, call_refs=plan.call_objects,
                                             again_at=utcnow_naive() + call_object_jobs.DELETE_AGAIN_AFTER)
        result.call_object_deletes_open = len(plan.call_objects)
        if plan.old_call_refs is not None:
            result.old_calls_listed = len(plan.old_call_refs)
        result.async_requests_erased = await asynctasks.erase_requests(db, org_id, full)
        result.comparisons_deleted = await comparisons.delete_for_calls(db, org_id, full)
        result.reviews_deleted = await reviews.delete_ids(db, org_id, plan.reviews)
        result.marks_deleted = await marks.delete_ids(db, org_id, plan.marks)
        keys = await media.delete_answer_rows(db, org_id, answered)
        await finish_archive_erasure(db, erased)
        await db.commit()
    keys.extend(replay_objects)
    await media.delete_objects(keys)
    _log.info("call data erasure for org %s: %s", org_id, json.dumps(result.to_json(), sort_keys=True))
    return result


def _needles(values: list[str]) -> list[str]:
    """Each value lower-cased, and as a URL query would carry it."""
    out: set[str] = set()
    for value in values:
        v = value.strip().lower()
        if v:
            out |= {v, quote(v, safe="").lower(), quote_plus(v, safe="").lower()}
    return sorted(out)


# RFC 8259 string escapes: a UTF-16 surrogate pair, one `\uXXXX` unit, or a one-letter escape.
_JSON_ESCAPE = re.compile(
    r"\\(?:u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|([\"\\/bfnrt]))")
_JSON_SHORT = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _json_unescaped(text: str) -> str:
    """`text` with each JSON string escape replaced by the character it stands for, left to right
    in one pass. A lone surrogate and anything that is not a complete escape stay as written."""
    def one(m: re.Match) -> str:
        high, low, unit, short = m.groups()
        if high:
            return chr(0x10000 + ((int(high, 16) - 0xD800) << 10) + (int(low, 16) - 0xDC00))
        if unit:
            code = int(unit, 16)
            return m.group(0) if 0xD800 <= code <= 0xDFFF else chr(code)
        return _JSON_SHORT[short]
    return _JSON_ESCAPE.sub(one, text)


def _json_escaped(value: str) -> set[str]:
    """`value` as an ASCII-only JSON encoder writes it inside a string, solidus bare or escaped."""
    out = json.dumps(value, ensure_ascii=True)[1:-1].lower()
    return {out, out.replace("/", "\\/")}


async def patiently[T](read: Callable[[], Awaitable[T]]) -> T:
    """The answer of a read of old calls, which is asked again when it fails."""
    for _ in range(_OLD_TRIES - 1):
        try:
            return await read()
        except old_calls.OldCallsUnavailable:
            await asyncio.sleep(old_calls.RETRY_AFTER_S)
    return await read()


async def _old_pages(org_id: int, since: datetime, session_factory) -> AsyncIterator[list[CallRecord]]:
    """The team's calls since `since` that ClickHouse has, a page at a time; nothing when none is
    configured. Raises `OldCallsUnavailable`. One query at a time and a pause at least as long after
    it: the places at ClickHouse are few, and customers' reads need them."""
    line = old_calls.line()
    if line is None:
        return
    async with session_factory() as db:
        await _bounded(db)
        team_since = (await db.execute(select(Org.created_at).where(Org.id == org_id))).scalar()
    if team_since is None:
        return
    scope, after = old_calls.Scope(org_id, team_since, None, None), None
    # A page that brings the requests too is far larger.
    size = min(_FIND_PAGE, _FIND_OLD_PAGE) if get_settings().old_calls_request_text else _FIND_OLD_PAGE

    async def timed_page() -> tuple[list[CallRecord], float]:
        began = time.monotonic()
        page = await old_calls.oldest_by_time(scope, line, limit=size, since=since, after=after, request_text=True)
        return page, time.monotonic() - began

    while True:
        page, took = await patiently(timed_page)
        yield page
        if len(page) < size:
            return
        after = (page[-1].created_at, page[-1].id)
        await asyncio.sleep(max(_FIND_PAUSE_S, took))


async def _archived_requests(key_hashes: list[str], session_factory) -> dict[str, tuple]:
    """key hash -> its stored request (URL, body), for the keys on file."""
    found: dict[str, tuple] = {}
    for start in range(0, len(key_hashes), _FIND_PAGE):
        async with session_factory() as db:
            await _bounded(db)
            found |= {h: (url, body) for h, url, body in (await db.execute(
                select(ArchiveKey.key_hash, ArchiveKey.req_url, ArchiveKey.req_body)
                .where(ArchiveKey.key_hash.in_(key_hashes[start:start + _FIND_PAGE])))).all()}
    return found


def _after(calls, after: tuple[datetime, int]) -> tuple:
    """The rows past this (created_at, id). In that order and not by id, since a call can have a lower
    id than one made before it; the first condition alone is what the (org_id, created_at) index serves."""
    at, row_id = after
    return calls.created_at >= at, or_(calls.created_at > at, calls.id > row_id)


async def _replaced_pages(org_id: int, since: datetime, session_factory) -> AsyncIterator[Sequence]:
    """(call ref, error request, error response) of the team's calls since `since` in the table that
    `callrecord` replaced, a page at a time: only it still has those of the weeks dropped here."""
    after = (since, 0)
    while True:
        async with session_factory() as db:
            await _bounded(db)
            if (replaced := await _replaced_table(db)) is None:
                return
            c = replaced.c
            rows = (await db.execute(
                select(c.id, c.created_at, c.call_ref, c.error_request, c.error_response)
                .where(c.org_id == org_id, *_after(c, after))
                .order_by(c.created_at, c.id).limit(_FIND_PAGE))).all()
        yield [row[2:] for row in rows]
        if len(rows) < _FIND_PAGE:
            return
        after = (rows[-1].created_at, rows[-1].id)
        await asyncio.sleep(_FIND_PAUSE_S)


async def find_calls(org_id: int, values: list[str], *, days: int = 30,
                     session_factory=session_maker) -> dict:
    """The team's calls in the last `days` whose upstream URL, stored request (the archive's
    request shape), error evidence, comparison input or async task request carries one of `values` -> {call_refs, matched_in, ...}.

    For locating what an erasure request covers. Read-only, and the values never appear in the
    output: only call refs and where each matched. Pages of the team's calls, one capped
    statement each. Calls that ClickHouse has are searched there too; when it or object storage cannot be
    read, old calls are known to be out of reach or a week is being dropped, the answer is an `error` and
    no list. `searched_in_part` names the calls whose request was cut and is nowhere whole."""
    days = max(1, min(int(days), FIND_MAX_DAYS))
    needles = _needles(values)
    if not needles:
        return {"org_id": org_id, "days": days, "error": "no values given"}
    since = utcnow_naive() - timedelta(days=days)
    matched: dict[str, set[str]] = {}
    scanned = 0
    async with session_factory() as db:
        await _bounded(db)
        if await _misses_old_calls(db):
            return {"org_id": org_id, "days": days, "error": OLD_CALLS_NOT_SEARCHED}
    after = (since, 0)

    def hit(*parts) -> bool:
        blob = " ".join(p.decode("utf-8", "replace") if isinstance(p, bytes) else p
                        for p in parts if p)
        lowered = blob.lower()
        if any(n in lowered for n in needles):
            return True
        if "\\" not in blob:
            return False
        decoded = _json_unescaped(blob).lower()
        return any(n in decoded for n in needles)

    in_part: set[str] = set()

    async def search_texts(calls: Sequence) -> None:
        """The requests that the rows of calls kept as objects hold, and the object of each that was cut."""
        cut = []
        for c in calls:
            if c.call_ref and c.request_text is not None:
                if hit(c.request_text):
                    matched.setdefault(c.call_ref, set()).add("archive_request")
                elif c.request_text.endswith(call_objects.CUT):
                    cut.append(c)
        for start in range(0, len(cut), _FIND_OBJECTS_AT_ONCE):
            group = cut[start:start + _FIND_OBJECTS_AT_ONCE]
            frames = await asyncio.gather(*(call_objects.read(c, session_factory=session_factory) for c in group),
                                          return_exceptions=True)
            for c, frame in zip(group, frames, strict=True):
                if isinstance(frame, BaseException):
                    raise frame
                if frame is None or frame.request.data is None:
                    in_part.add(c.call_ref)
                elif hit(frame.facts["url"], frame.request.data):
                    matched.setdefault(c.call_ref, set()).add("archive_request")

    old_scanned, texts_there = 0, get_settings().old_calls_request_text
    try:
        async for page in _old_pages(org_id, since, session_factory):
            old_scanned += len(page)
            if texts_there:
                await search_texts(page)
            requests = await _archived_requests(
                sorted({c.archive_key_hash for c in page if c.call_ref and c.archive_key_hash}), session_factory)
            for c in page:
                if not c.call_ref:
                    continue
                if hit(c.path):
                    matched.setdefault(c.call_ref, set()).add("request_url")
                if hit(*requests.get(c.archive_key_hash, ())):
                    matched.setdefault(c.call_ref, set()).add("archive_request")
    except old_calls.OldCallsUnavailable:
        return {"org_id": org_id, "days": days, "error": OLD_CALLS_UNREADABLE}
    except call_objects.Unreachable:
        return {"org_id": org_id, "days": days, "error": OBJECTS_UNREADABLE}

    while True:
        async with session_factory() as db:
            await _bounded(db)
            rows = (await db.execute(
                select(CallRecord.id, CallRecord.created_at, CallRecord.call_ref, CallRecord.path, CallRecord.error_request,
                       CallRecord.error_response, CallRecord.org_id, CallRecord.endpoint_id, CallRecord.archive_key_hash,
                       CallRecord.archive_content_hash, CallRecord.request_text, ArchiveKey.req_url, ArchiveKey.req_body)
                .outerjoin(ArchiveKey, ArchiveKey.key_hash == CallRecord.archive_key_hash)
                .where(CallRecord.org_id == org_id, *_after(CallRecord, after))
                .order_by(CallRecord.created_at, CallRecord.id).limit(_FIND_PAGE))).all()
        if not rows:
            break
        after = (rows[-1].created_at, rows[-1].id)
        scanned += len(rows)
        try:
            await search_texts(rows)
        except call_objects.Unreachable:
            return {"org_id": org_id, "days": days, "error": OBJECTS_UNREADABLE}
        for row in rows:
            if not row.call_ref:
                continue
            if hit(row.path):
                matched.setdefault(row.call_ref, set()).add("request_url")
            if hit(row.req_url, row.req_body):
                matched.setdefault(row.call_ref, set()).add("archive_request")
            if hit(row.error_request, row.error_response):
                matched.setdefault(row.call_ref, set()).add("error_evidence")
        if len(rows) < _FIND_PAGE:
            break
        await asyncio.sleep(_FIND_PAUSE_S)

    # Last, so that a swap of the two tables during the search is seen here.
    async for page in _replaced_pages(org_id, since, session_factory):
        for call_ref, *evidence in page:
            if call_ref and hit(*evidence):
                matched.setdefault(call_ref, set()).add("error_evidence")

    async with session_factory() as db:
        await _bounded(db)
        if hidden := await _half_dropped(db):
            return {"org_id": org_id, "days": days, "error": hidden[0]}
        rows = (await db.execute(
            select(CallComparison.call_ref, CallComparison.input)
            .where(CallComparison.org_id == org_id, CallComparison.created_at >= since,
                   or_(*(CallComparison.input.icontains(n, autoescape=True)
                         for n in sorted(set(needles).union(*(_json_escaped(n) for n in needles)))))))).all()
    for call_ref, _ in rows:
        matched.setdefault(call_ref, set()).add("comparison_input")

    async with session_factory() as db:
        await _bounded(db)
        tasks = (await db.execute(
            select(AsyncTaskRecord.call_id, AsyncTaskRecord.settlement_basis)
            .where(AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.created_at >= since))).all()
    for call_id, basis in tasks:
        if hit(json.dumps(basis or {}, ensure_ascii=False)):
            matched.setdefault(call_id, set()).add("async_request")

    refs = sorted(matched)
    return {"org_id": org_id, "days": days, "calls_scanned": scanned,
            **({"old_calls_scanned": old_scanned, "old_request_texts_searched": texts_there}
               if old_calls.line() is not None else {}),
            **({"searched_in_part": sorted(in_part)} if in_part else {}),
            "calls_matched": len(refs),
            "call_refs": refs, "matched_in": {r: sorted(matched[r]) for r in refs}}
