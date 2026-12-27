"""Provider calls per minute, counted before `tool_called` is sampled.

See docs/context/architecture/data-model.md ("Call sampling").
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from .. import analytics

EVENT = "provider_call_minute"
_DIMENSIONS = ("endpoint_id", "status_code", "refused_by", "capacity_signal", "failure_kind")
_minutes: dict[str, Counter[tuple]] = {}


def count(batch: list[dict]) -> None:
    for item in batch:
        props = item["properties"]
        if item["event"] == "tool_called" and props.get("tier") == "platform" and not props.get("cached"):
            minute = _minutes.setdefault(item["timestamp"][:16], Counter())
            minute[tuple(props.get(name) for name in _DIMENSIONS)] += 1


def pending() -> bool:
    return bool(_minutes)


def emit(*, force: bool = False) -> None:
    """Queue one event per minute that is over (with `force`, also the running one)."""
    now = datetime.now(timezone.utc).isoformat()[:16]
    for minute in sorted(_minutes):
        if force or minute < now:
            rows = [dict(zip(_DIMENSIONS, key)) | {"calls": calls} for key, calls in _minutes.pop(minute).items()]
            analytics.capture(analytics.SERVER_DISTINCT_ID, EVENT, {"minute": f"{minute}:00Z", "rows": rows})
