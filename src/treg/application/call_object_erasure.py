"""Erase all the calls that a team has kept as objects so far, whether the team stays or is gone
(docs/context/architecture/archive.md, "Call objects").

`erase_archive` is the request of a team that stays: it hides them at once, clears their rows and
lists them for the copies outside this database. `erase_team`, run by the worker, deletes the objects."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial

from sqlalchemy import func, select

from .. import call_frames
from ..call_frames import FrameError
from ..config import get_settings
from ..domain.governance import call_object_cutoffs, call_object_jobs, call_removals
from ..domain.governance.call_object_cutoffs import Cutoff
from ..infra import object_store, team_guard
from ..infra.db import only_one_run, session_maker
from ..infra.object_store import CallObject, CallObjectStore, ObjectStoreError
from ..models import CallRecord, Org
from ..timeutil import utcnow_naive
from . import call_data_erasure, call_objects, evidence_retention, old_calls
from .archive_erasure import NotOptedOut, opted_out

log = logging.getLogger("treg.call_objects")

_AT_ONCE = 16


# Copies outside this database read the whole list of removals again and again. It is known to work with
# 100,000; the margin is for what others list meanwhile. A team with more needs a list by team and time first.
LISTED_MAX = 90_000
_CLEAR_BATCH = 500
RUN_LOCK_KEY = 0x65726F62  # "erob"; one run at a time, or two could pass `LISTED_MAX` together
_WALK, _OLD_WALK = timedelta(days=1), timedelta(days=7)
_PAUSE_S = 0.2
# A row is made this long before it commits, at most: further back, the walk has seen it.
_IN_FLIGHT = timedelta(minutes=10)
# Object storage says when an object was stored by its own clock, some to the second.
_CLOCKS = timedelta(minutes=1)


class Refused(ValueError):
    """The erasure cannot be complete, so nothing was changed."""


async def erase_archive(org_id: int, *, progress: Callable[[dict], None] | None = None) -> int | None:
    """`_erase_archive`, one at a time where removals are counted."""
    if old_calls.line() is None:
        return await _erase_archive(org_id, progress)
    async with only_one_run(RUN_LOCK_KEY) as alone:
        if not alone:
            raise Refused("another team's archive is being erased, and the two together could list too many removals; "
                          "nothing was erased, run it again after that")
        return await _erase_archive(org_id, progress)


async def _erase_archive(org_id: int, progress: Callable[[dict], None] | None) -> int | None:
    """-> how many calls lost what was kept of them, or None where no call can be kept so or the team is gone. The objects
    are still to be deleted, by the worker. Raises `NotOptedOut` and `Refused` before any change."""
    async with session_maker() as db:
        team = await _opted_out_team(db, org_id)
    if team is None:
        if await opted_out(org_id, session_maker):
            return None     # the team is gone, and its deletion left a cutoff
        finished = await _finish(org_id, progress)
        raise NotOptedOut(f"org {org_id} is still in the archive; opt it out first" + (
            f" ({finished} calls that an earlier run had left were cleared now, nothing newer)" if finished else ""))
    walked_at = utcnow_naive()
    if (refs := await kept(org_id)) is None:
        return None
    async with session_maker() as db:
        # The order in which a deletion of the team locks. After the second guard every audit batch has
        # ended or sees the cutoff, so it can be this very moment: each call it takes has its row by
        # now, or gets it without its request.
        await team_guard.share(db, org_id, guard=team_guard.AUDIT_GUARD)
        await team_guard.exclusive(db, org_id, guard=team_guard.ERASURE_GUARD)
        now = utcnow_naive()
        if await _opted_out_team(db, org_id) != team:
            raise Refused("the team was deleted or opted in again meanwhile; nothing was erased")
        late = set((await db.execute(select(CallRecord.call_ref).where(
            CallRecord.org_id == org_id, CallRecord.created_at >= walked_at - _IN_FLIGHT,
            CallRecord.request_text.is_not(None), CallRecord.call_ref != ""))).scalars())
        await call_object_jobs.drop_team(db, org_id)
        await call_object_cutoffs.erase_before(db, org_id, now, again_at=now + call_object_jobs.DELETE_AGAIN_AFTER)
        await db.commit()
    return await _clear_all(org_id, sorted({*refs, *late}), progress)


async def _finish(org_id: int, progress: Callable[[dict], None] | None) -> int:
    """Clear the rows that a run left when it broke off after its cutoff -> how many. A row is made after its
    call began, and one made after the cutoff for a call from before was written without its request."""
    async with session_maker() as db:
        before = await call_object_cutoffs.before(db, org_id)
    return await _clear_all(org_id, await kept(org_id, until=before) or [], progress) if before else 0


async def _clear_all(org_id: int, refs: list[str], progress: Callable[[dict], None] | None) -> int:
    for start in range(0, len(refs), _CLEAR_BATCH):
        await _clear(org_id, refs[start:start + _CLEAR_BATCH])
        if progress:
            progress({"phase": "call_objects", "calls": min(start + _CLEAR_BATCH, len(refs)), "of": len(refs)})
        await asyncio.sleep(_PAUSE_S)
    return len(refs)


async def _opted_out_team(db, org_id: int) -> tuple[datetime, datetime] | None:
    """What tells this team, and this opting out, from a later one."""
    row = (await db.execute(select(Org.created_at, Org.archive_opt_out_at).where(
        Org.id == org_id, Org.archive_opt_out_at.is_not(None)))).first()
    return row and tuple(row)


def old_calls_not_asked() -> bool:
    """Whether ClickHouse has old calls of which nobody here can say how they are kept."""
    return old_calls.line() is not None and not get_settings().old_calls_request_text


async def kept(org_id: int, *, until: datetime = datetime.max) -> list[str] | None:
    """The team's calls whose row, made before `until`, says that they are kept as objects, here and in ClickHouse. None where
    there is no bucket and no such call. Raises `Refused` when an erasure could not be complete.
    Object storage is not asked: a registry that keeps no call so may not let it be listed."""
    line = old_calls.line()
    async with session_maker() as db:
        if (await db.execute(select(Org.id).where(Org.id == org_id))).first() is None:
            return None     # its deletion left a cutoff
        uploads = await call_object_jobs.any_upload_of_team(db, org_id)
        listed = await call_removals.listed(db) if line is not None else 0
        first, last = (await db.execute(select(func.min(CallRecord.created_at), func.max(CallRecord.created_at))
                                        .where(CallRecord.org_id == org_id))).one()
    refs: set[str] = set()

    def add(more: set[str]) -> None:
        refs.update(more)
        if line is not None and refs and listed + len(refs) > LISTED_MAX:
            raise Refused(f"over {LISTED_MAX - listed} calls would join the {listed} removals that ClickHouse's copy "
                          f"reads whole, over the {LISTED_MAX} it may take; it needs removals by team and time first; "
                          "nothing was erased")

    while first is not None and first <= last and first < until:
        began = time.monotonic()
        async with session_maker() as db:
            add(set((await db.execute(select(CallRecord.call_ref).where(
                CallRecord.org_id == org_id, CallRecord.created_at >= first,
                CallRecord.created_at < min(first + _WALK, until),
                CallRecord.request_text.is_not(None), CallRecord.call_ref != "").distinct()
                .limit(LISTED_MAX + 1 if line is not None else None))).scalars()))
        first += _WALK
        await asyncio.sleep(min(_PAUSE_S, time.monotonic() - began))
    if line is not None and not old_calls_not_asked():
        try:
            async for more in _kept_in_clickhouse(org_id, min(line, until)):
                add(more)
        except old_calls.OldCallsUnavailable:
            raise Refused(call_data_erasure.OLD_CALLS_UNREADABLE) from None
    if call_objects.store() is None:
        if uploads or refs:
            raise Refused("this team has calls kept as objects, and no bucket is configured here "
                          "(TREG_ARCHIVE_OBJECT_STORE_*); nothing was erased")
        return None
    if old_calls_not_asked() and (uploads or refs):
        raise Refused("this team has calls kept as objects, and those that only ClickHouse has cannot be told "
                      "without TREG_OLD_CALLS_REQUEST_TEXT; nothing was erased")
    return sorted(refs)


async def _kept_in_clickhouse(org_id: int, line: datetime) -> AsyncIterator[set[str]]:
    """Those not listed as removed yet. One query at a time, with a pause as long as it took: customers'
    reads need the few places there."""
    async with session_maker() as db:
        since = (await db.execute(select(Org.created_at).where(Org.id == org_id))).scalar()
    while since is not None and since < line:
        began = time.monotonic()
        found = await call_data_erasure.patiently(partial(
            old_calls.kept_as_objects, old_calls.Scope(org_id, since, None, None), line,
            since=since, until=since + _OLD_WALK, limit=LISTED_MAX + 1))
        took = time.monotonic() - began
        if len(found) > LISTED_MAX:     # cut off: an erasure meanwhile could bring it below the limit again
            raise Refused(f"over {LISTED_MAX} calls of one week are kept as objects, more than ClickHouse's copy may take; "
                          "it needs removals by team and time first; nothing was erased")
        async with session_maker() as db:
            yield found - {ref for _, ref in await call_removals.removed(db, [(org_id, ref) for ref in found])}
        since += _OLD_WALK
        await asyncio.sleep(max(_PAUSE_S, took))


async def _clear(org_id: int, refs: list[str]) -> None:
    async with session_maker() as db:
        # Before any row is locked, as an erasure of named calls does.
        await team_guard.share(db, org_id, guard=team_guard.AUDIT_GUARD)
        await evidence_retention.erase_for_calls(db, org_id, evidence=[], unlink=refs, trim=[])
        await db.commit()


def _over(deadline: float) -> bool:
    return time.monotonic() >= deadline


@dataclass
class Pass:
    """What one pass over a team's objects did, or a part of one."""

    position: str | None              # the last object it is done with
    deleted: int = 0
    unreadable: int = 0               # stored around the cutoff, and nobody can say when their call began
    whole: bool = False
    failed: str | None = None         # why storage ended it


async def erase_team(bucket: CallObjectStore, team: Cutoff, *, deadline: float) -> Pass:
    """Delete the objects of the calls before the team's cutoff, from after `team.position` on."""
    done = Pass(team.position)
    group: list[CallObject] = []
    try:
        async for found in bucket.list_calls(team.org_id, after=team.position):
            group.append(found)
            if len(group) == _AT_ONCE:
                await _delete_group(bucket, team, group, done)
                group = []
                if _over(deadline):
                    return done
        await _delete_group(bucket, team, group, done)
    except ObjectStoreError as exc:
        done.failed = exc.reason
        return done
    done.whole = True
    return done


async def _delete_group(bucket: CallObjectStore, team: Cutoff, group: list[CallObject], done: Pass) -> None:
    results = await asyncio.gather(*(_delete(bucket, team, found) for found in group), return_exceptions=True)
    if failed := next((one for one in results if isinstance(one, BaseException)), None):
        raise failed if isinstance(failed, ObjectStoreError) else ObjectStoreError(
            object_store.failure_reason(failed)) from None
    done.deleted += results.count(True)
    done.unreadable += results.count(None)
    if group:
        done.position = group[-1].name


async def _delete(bucket: CallObjectStore, team: Cutoff, found: CallObject) -> bool | None:
    """-> whether it was deleted, or None when it cannot be judged."""
    if before := await _began_before(bucket, team, found):
        await bucket.delete_call(found.name)
    return before


async def _began_before(bucket: CallObjectStore, team: Cutoff, found: CallObject) -> bool | None:
    stored_at = found.modified_at.astimezone(UTC).replace(tzinfo=None) if found.modified_at.tzinfo else found.modified_at
    if stored_at < team.before - _CLOCKS:
        return True
    if stored_at > team.again_at + _CLOCKS or (data := await bucket.get_call(found.name)) is None:
        return False
    try:
        frame = await asyncio.to_thread(call_frames.unpack, data, org_id=team.org_id, call_ref=found.name.split("/")[2])
        return call_objects.began_at(frame) < team.before
    except FrameError as exc:
        log.error("call object cannot be judged for an erasure: %s", exc.reason)
        return None
