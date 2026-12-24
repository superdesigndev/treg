"""The hourly team accounts sweep, `treg-worker team-accounts sweep`
(docs/context/architecture/team-accounts.md, "The sweep").

Independent steps, each bounded in time and in rows: close the accounts of deleted teams, apply
the events a provider gave up delivering, delete events past their retention, then count the
closes that have kept failing. A step that fails is reported and the next one still runs. Every
provider call runs with no session open; each database step is a short session of its own.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import httpx

from ..config import get_settings, platform_setting_name
from ..domain import team_accounts
from ..infra.db import session_maker
from ..timeutil import utcnow_naive
from . import team_account_events
from .team_accounts import _APIS, close_gone

log = logging.getLogger("treg.team_accounts")

# Each step ends well within the hour between runs.
STEP_S = 10 * 60
# Events are kept this long, far longer than the catch-up looks back.
KEEP_EVENTS = timedelta(days=30)
_DELETE_BATCH = 1000
_DELETE_BATCHES = 50
# A close still failing this long after its first attempt makes the run fail, so the scheduler
# alerts; a close that fails now and then does not.
CLOSE_ALERT_AFTER = timedelta(days=1)


async def _step(out: dict, name: str, work) -> None:
    try:
        async with asyncio.timeout(STEP_S):
            out[name] = await work()
    except Exception as exc:
        log.exception("team accounts sweep: %s failed", name)
        out[name] = {"error": type(exc).__name__}


async def _catch_up(client: httpx.AsyncClient) -> dict:
    out = {}
    for provider, api in _APIS.items():
        main_key = get_settings().platform_credential(platform_setting_name(provider), None)
        if main_key and team_account_events.configured(provider):
            out[provider] = await team_account_events.catch_up(provider, api, main_key, client)
    return out


async def _delete_old_events() -> dict:
    before = utcnow_naive() - KEEP_EVENTS
    deleted = 0
    for _ in range(_DELETE_BATCHES):
        async with session_maker() as db:
            done = await team_accounts.delete_events_before(db, before, limit=_DELETE_BATCH)
            await db.commit()
        deleted += done
        if done < _DELETE_BATCH:
            break
    return {"deleted": deleted}


async def _failing_closes() -> int:
    async with session_maker() as db:
        return await team_accounts.closes_failing_since(db, utcnow_naive() - CLOSE_ALERT_AFTER)


async def sweep(client: httpx.AsyncClient, *, limit: int = 50) -> dict:
    """Run every step; `failing_closes` counts the accounts still not closed a day after their
    first attempt, the one condition the run fails on."""
    out: dict = {}
    await _step(out, "close", lambda: close_gone(client, limit=limit))
    await _step(out, "catch_up", lambda: _catch_up(client))
    await _step(out, "cleanup", _delete_old_events)
    await _step(out, "failing_closes", _failing_closes)
    return out


def failed(result: dict) -> bool:
    failing = result.get("failing_closes")
    return isinstance(failing, int) and failing > 0
