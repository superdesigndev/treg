"""Which `tool_called` events PostHog gets in full, and which are sampled.

See docs/context/architecture/data-model.md ("Call sampling").
"""
from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from datetime import datetime, timezone

from .. import analytics
from ..config import get_settings
from . import kv

EVENT = "tool_called"
SESSION_FIRST = 10               # calls a session keeps in full before it has searched
_SEARCH_WINDOW_S = 1800          # the episode window of the search analysis
_DAY_S = 86_400
_restarts: set[asyncio.Task] = set()


def _key(kind: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]
    return f"treg:call-events:v1:{kind}:{digest}"


def _session(props: dict) -> str | None:
    caller = props.get("mcp_caller") or props.get("session")
    return _key("session", caller) if caller else None


def _active() -> bool:
    return analytics.enabled() and get_settings().tool_called_sample_percent < 100


def searched(props: dict) -> None:
    """A search restarts its session's quota, so the calls it leads to are kept."""
    try:
        session = _session(props)
        if session is None or not _active():
            return
        task = asyncio.get_running_loop().create_task(kv.store().restart_call_events(session, _SEARCH_WINDOW_S))
        _restarts.add(task)
        task.add_done_callback(_restarts.discard)
    except Exception:  # noqa: BLE001 - analytics must never surface into a caller's path
        pass


async def select(batch: list[dict]) -> list[dict]:
    """`batch` without the calls sampled out; every call left carries its `sample_weight`."""
    calls = [item for item in batch if item["event"] == EVENT]
    if not calls or not _active():
        for item in calls:
            item["properties"]["sample_weight"] = 1.0
        return batch
    limit = get_settings().tool_called_full_limit
    day = datetime.now(timezone.utc).date().isoformat()
    counted: list[tuple[dict, str, str | None]] = []
    for item in calls:
        props = item["properties"]
        props["sample_weight"] = 1.0
        if props.get("outcome") != "gateway_failed":
            user = _key("user", day, str(props.get("team") or ""), item["distinct_id"])
            counted.append((item, user, _session(props)))
    users = Counter(user for _, user, _ in counted)
    sessions = Counter(session for _, _, session in counted if session)
    totals = await kv.store().count_call_events(
        users, sessions, user_ttl_s=_DAY_S, session_start=max(0, limit - SESSION_FIRST), session_ttl_s=_DAY_S)
    used = {key: totals[key] - uses for key, uses in (users + sessions).items()} if totals is not None else None
    dropped: set[int] = set()
    for item, user, session in counted:
        full = False
        for key in (user, session):
            if used is not None and key is not None:
                used[key] += 1
                full = full or used[key] <= limit
        if full:
            continue
        # A routed call sends one event per attempt (`<call_ref>:r<n>`): keep all of them or none.
        call_ref = item["properties"].get("call_ref")
        weight = analytics.sample_weight(get_settings().tool_called_sample_percent,
                                         call_ref.split(":")[0] if call_ref else None)
        if weight is None:
            dropped.add(id(item))
        else:
            item["properties"]["sample_weight"] = weight
    return [item for item in batch if id(item) not in dropped]
