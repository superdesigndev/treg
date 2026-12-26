"""ComputeSDK sandboxes: what treg's key accepts, what a sandbox costs, and what one is.

A sandbox runs, and is billed, until its lifetime ends, whatever the caller does. So on treg's key
the caller names the size and the lifetime, and pays the whole lifetime at the rate of the machine
the sandbox was placed on."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from . import Answer, Request, at

SIZES = ("xsmall", "small", "medium", "large")
_SHORTEST_MS = 60_000
_LONGEST_MS = 3_600_000
_HOUR_MS = 3_600_000
_YEAR_MS = 366 * 24 * _HOUR_MS

# Every other field needs an object of the ComputeSDK account itself (a secret, a repository, a
# snapshot, a template, a disk, a provider key), changes who pays or when, or starts work a create
# that fails would leave unpaid. ComputeSDK's managed hosts, the only ones treg's account has,
# refuse an `image`. A field ComputeSDK adds later stays off treg's key until it is read and listed
# here.
_CREATE_FIELDS = frozenset({
    "size", "timeoutMs", "label", "ports", "region", "regionMode", "provider", "only",
    "ignore", "strategy", "requiredCapabilities",
})


def create(request: Request) -> dict | None:
    return _refused(request.body, _CREATE_FIELDS)


def plan(request: Request) -> dict | None:
    """A dry run takes what a create takes, so a plan that places is one treg's key can create.
    Without `dryRun: true` the same request is a create, and this row charges nothing."""
    if at(request.body, "dryRun") is not True:
        return {"parameter": "body.dryRun", "expected": True,
                "message": "A dry run takes dryRun: true; computesdk.sandboxes.create starts a sandbox"}
    return _refused(request.body, _CREATE_FIELDS | {"dryRun"})


def _refused(body: object, allowed: frozenset[str]) -> dict | None:
    if not isinstance(body, dict):
        return {"parameter": "body", "expected": "a JSON object",
                "message": "A sandbox on treg's key takes a JSON object with size and timeoutMs"}
    for name in body:
        if name not in allowed:
            hint = ("use computesdk.sandboxes.plan for a dry run" if name == "dryRun"
                    else "connect your own ComputeSDK key to use it")
            return {"parameter": f"body.{str(name)[:80]}", "expected": sorted(allowed),
                    "message": f"A sandbox on treg's key does not take {str(name)[:80]}; {hint}"}
    if body.get("size") not in SIZES:
        return {"parameter": "body.size", "expected": list(SIZES),
                "message": "A sandbox on treg's key takes a size: " + ", ".join(SIZES)}
    lifetime = body.get("timeoutMs")
    if not isinstance(lifetime, int) or isinstance(lifetime, bool) or not _SHORTEST_MS <= lifetime <= _LONGEST_MS:
        return {"parameter": "body.timeoutMs", "expected": [_SHORTEST_MS, _LONGEST_MS],
                "message": "A sandbox on treg's key takes timeoutMs, its lifetime in milliseconds: "
                           f"{_SHORTEST_MS} (1 minute) to {_LONGEST_MS} (1 hour). You pay the whole "
                           "lifetime when it starts; computesdk.sandboxes.extend adds time"}
    if body.get("strategy", "auto") not in ("auto", "cheapest"):
        return {"parameter": "body.strategy", "expected": ["auto", "cheapest"],
                "message": "A sandbox on treg's key takes strategy auto or cheapest"}
    return None


def lifetime_held(request: Request) -> dict | None:
    """The whole lifetime at the dearest listed rate for the size: which machine runs it is known
    only once it is placed."""
    size, lifetime = at(request.body, "size"), at(request.body, "timeoutMs")
    if size not in SIZES or not _number(lifetime):
        return {"large": 1}
    return {size: lifetime / _HOUR_MS}


def lifetime_billed(request: Request, answer: Answer) -> dict | None:
    """The lifetime the provider gave at the rate it placed the sandbox at. None, which bills the
    hold, when the answer names no rate or no lifetime."""
    rate = at(answer.body, "sandbox", "placement", "rateUsd", "perHour")
    lifetime = at(answer.body, "sandbox", "timeoutMs")
    if not _number(rate) or not _number(lifetime):
        return None
    return {"credit": rate * lifetime / _HOUR_MS}


def sandbox(document: object) -> dict | None:
    """{id, expires_at, details} of the sandbox an answer describes, or None when it describes none.
    `expires_at` is when it was destroyed, else its creation plus its lifetime."""
    found = at(document, "sandbox")
    upstream_id = at(found, "id")
    created = _time(at(found, "createdAt"))
    lifetime = at(found, "timeoutMs")
    paused = at(found, "pausedMs")
    lasts = lifetime + (paused if _number(paused) else 0) if _number(lifetime) else None
    if not isinstance(upstream_id, str) or created is None or lasts is None or lasts > _YEAR_MS:
        return None
    ends = created + timedelta(milliseconds=lasts)
    if at(found, "status") == "destroyed":
        ends = min(ends, _time(at(found, "destroyedAt")) or ends)
    placement = at(found, "placement")
    details = {
        "runs_on": at(found, "provider"),
        "size": at(placement, "size"),
        "cpus": at(placement, "box", "resources", "cpus"),
        "memory_mb": at(placement, "box", "resources", "memoryMb"),
        "region": at(found, "attach", "region"),
        "image": at(found, "image"),
        "lifetime_ms": lifetime,
        "extendable": at(found, "capabilities", "extend"),
    }
    return {"id": upstream_id, "expires_at": ends,
            "details": {key: value for key, value in details.items()
                        if isinstance(value, (str, int, float)) and value != ""}}


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _time(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
