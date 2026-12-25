"""Crustdata's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from . import Answer, Request


def job_rows(request: Request) -> int:
    """The job rows a search asks for: `limit`, else the vendor's 20. An aggregation-only search
    (`limit: 0`) holds one row; the charge header settles it."""
    body = request.body if isinstance(request.body, dict) else {}
    asked = body.get("limit")
    if isinstance(asked, str) and asked.isascii() and asked.isdigit():
        asked = int(asked[:9])
    if isinstance(asked, bool) or not isinstance(asked, int):
        return 20
    return max(1, min(asked, 1000))


def nothing_identified(request: Request | None, answer: Answer) -> bool:
    """No company matched any identifier sent: a list in which no item carries `matches`."""
    items = answer.body
    return isinstance(items, list) and not any(isinstance(item, dict) and item.get("matches") for item in items)
