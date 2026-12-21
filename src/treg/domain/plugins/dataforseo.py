"""DataForSEO: the billed units a request asks for, read from the task array its routes take."""

from __future__ import annotations

from . import Request

_LIMIT_DEFAULT, _LIMIT_MAX = 100, 1000
_DEPTH_DEFAULT, _DEPTH_MAX, _BLOCK = 20, 200, 20


def _tasks(request: Request) -> list[dict]:
    body = request.body
    tasks = body if isinstance(body, list) else [body]
    return [task for task in tasks if isinstance(task, dict)]


def _whole(value: object, default: int, top: int) -> int:
    """A count from 1 to the maximum, the default when absent, and the maximum for anything else."""
    if value is None:
        return default
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 9:
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= top:
        return value
    return top


def limit_held(request: Request) -> int:
    """Items held for a Labs live route billed per returned item: the `limit` of the one task a live
    route bills."""
    tasks = _tasks(request)
    return _whole(tasks[0].get("limit") if tasks else None, _LIMIT_DEFAULT, _LIMIT_MAX)


def reviews_held(request: Request) -> int:
    """Reviews held for a reviews task_post billed per block of 20: each task's `depth` rounded up
    to whole blocks, twice over at `priority` 2."""
    held = 0
    for task in _tasks(request) or [{}]:
        depth = _whole(task.get("depth"), _DEPTH_DEFAULT, _DEPTH_MAX)
        held += -(-depth // _BLOCK) * _BLOCK * (2 if task.get("priority") in (2, "2") else 1)
    return held
