"""`Org.first_free_call_at`: when a team first got an answer from a sponsored call
(docs/context/architecture/policy-extensions.md, "The first free call").

Written beside the call, never by it: the answer waits for nothing here, and a failed write is only
logged. It takes a `background` connection, so a write waiting on a locked team row takes none from
the calls. A team is asked about at most once per `ASK_AGAIN_S` in a process, whatever came of it. That
outlasts the minute the sponsored service keeps a caller, so by then `caller.org` is a fresh read
and, once the time is set, says so itself."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict

from sqlalchemy import update

from ...infra.db import background_session_maker
from ...models import Org
from ...timeutil import utcnow_naive
from .types import CallerSnapshot

ASK_AGAIN_S = 120.0
WRITE_TIMEOUT_S = 5.0
MAX_WRITES = 1   # `BACKGROUND_CONSUMERS` holds one slot for it; a team past it is left to its next free call
MAX_TEAMS = 10_000
_clock = time.monotonic
_asked: OrderedDict[int, float] = OrderedDict()
_writing: set[asyncio.Task] = set()
_log = logging.getLogger("treg")


def note(caller: CallerSnapshot) -> None:
    """The team was just served a sponsored call. Costs a dictionary read once it is known."""
    org_id = caller.org_id
    if caller.org.first_free_call_at is not None or _asked.get(org_id, 0.0) > _clock():
        return
    if len(_writing) >= MAX_WRITES:
        return
    _asked[org_id] = _clock() + ASK_AGAIN_S
    _asked.move_to_end(org_id)
    while len(_asked) > MAX_TEAMS:
        _asked.popitem(last=False)
    task = asyncio.create_task(_record(org_id))
    _writing.add(task)
    task.add_done_callback(_writing.discard)


async def _record(org_id: int) -> None:
    """A conditional UPDATE, so of several processes that saw it empty only one writes."""
    try:
        async with asyncio.timeout(WRITE_TIMEOUT_S), background_session_maker() as db:
            await db.execute(update(Org).where(Org.id == org_id, Org.first_free_call_at.is_(None))
                             .values(first_free_call_at=utcnow_naive()))
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - the call was served; only the mark is late
        _log.warning("event=first_free_call_unwritten org_id=%s error=%s", org_id, type(exc).__name__)


async def drain() -> None:
    """Shutdown: wait for the writes still running, each bounded by `WRITE_TIMEOUT_S`."""
    while _writing:
        tasks = tuple(_writing)
        await asyncio.gather(*tasks, return_exceptions=True)
        _writing.difference_update(tasks)
