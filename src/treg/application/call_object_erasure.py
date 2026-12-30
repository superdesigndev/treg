"""Delete the call objects of a team up to its cutoff, listed by the team's prefix
(docs/context/architecture/archive.md, "Call objects")."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, timedelta

from .. import call_frames
from ..call_frames import FrameError
from ..domain.governance.call_object_cutoffs import Cutoff
from ..infra import object_store
from ..infra.object_store import CallObject, CallObjectStore, ObjectStoreError
from . import call_objects

log = logging.getLogger("treg.call_objects")

_AT_ONCE = 16
# Object storage says when an object was stored by its own clock, some to the second.
_CLOCKS = timedelta(minutes=1)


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
