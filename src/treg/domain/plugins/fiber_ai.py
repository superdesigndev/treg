"""Fiber AI's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from . import Request

_INTERPRETATION = 2  # credits, on the first page of a natural-language search only


def natural_language_credits(request: Request) -> int:
    """One credit per row asked for (`pageSize`, the vendor's 25 without one), plus the credits for
    reading the question on the first page, which is the one without a page token."""
    body = request.body if isinstance(request.body, dict) else {}
    size, token = body.get("pageSize"), body.get("pageToken")
    if isinstance(size, str) and size.isascii() and size.isdigit():
        size = int(size[:9])
    rows = max(1, size) if isinstance(size, int) and not isinstance(size, bool) else 25
    return rows + (0 if isinstance(token, str) and token.strip() else _INTERPRETATION)
