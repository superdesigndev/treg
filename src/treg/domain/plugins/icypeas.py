"""Icypeas's plugins (catalog schema v2, section 5): a bulk job's hold and bill, which each row
prices at its task's rate, and a reverse lookup's miss. The rates are the row's `price.rates`."""

from __future__ import annotations

import math
import re

from . import Answer, Request

_DECIMAL = re.compile(r"\d+(?:\.\d+)?")


def _rows(data: object) -> float | None:
    """The rows `data` holds: a list's length, or a positive number standing for one; None for
    anything else, an empty list included."""
    rows = len(data) if isinstance(data, list) else data
    if isinstance(rows, bool) or not isinstance(rows, (int, float)) or not math.isfinite(rows) or rows <= 0:
        return None
    if isinstance(data, list) and rows > 5000:
        return None
    return rows


def bulk_rows(request: Request) -> dict[str, float]:
    """Every row sent, at the email-verification rate for that task and the find rate for any
    other; a job whose `data` holds no rows, or more than 5,000, holds 5,000 rows at the find rate."""
    body = request.body if isinstance(request.body, dict) else {}
    rows = _rows(body.get("data"))
    if rows is None:
        return {"found": 5000}
    return {"tested" if body.get("task") == "email-verification" else "found": rows}


def _first(files: object, task: str) -> object:
    return next((item for item in files if isinstance(item, dict) and str(item.get("task")) == task), None) \
        if isinstance(files, list) else None


def _count(value: object) -> float | None:
    if isinstance(value, str) and _DECIMAL.fullmatch(value.strip()):
        value = float(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def bulk_billed(request: Request, answer: Answer) -> dict[str, float] | None:
    """The finished file's counts: each found email (`email-search`) and each domain with a hit
    (`domain-search`) at the find rate, each address tested (`email-verification`, `done`) at the
    verification rate, read off the first file of each task. None when no file reports a count,
    or a reported count is not a number of zero or more."""
    files = answer.body.get("files") if isinstance(answer.body, dict) else None
    found = tested = 0.0
    seen = False
    for task, field in (("email-search", "found"), ("domain-search", "found"), ("email-verification", "done")):
        item = _first(files, task)
        value = item.get(field) if isinstance(item, dict) else None
        if value is None:
            continue
        number = _count(value)
        if number is None:
            return None
        seen = True
        if field == "done":
            tested += number
        else:
            found += number
    return {"found": round(found, 9), "tested": round(tested, 9)} if seen else None


def not_found(request: Request | None, answer: Answer) -> bool:
    """A reverse lookup found no profile: an answer object whose `status` is not FOUND."""
    return isinstance(answer.body, dict) and answer.body.get("status") != "FOUND"
