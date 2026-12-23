"""LimaData's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from ...page_text import pages_miss
from . import Answer, Request


def no_page(request: Request | None, answer: Answer) -> bool:
    """No page with content came back: none at all, or only empty and wall pages."""
    return pages_miss(answer.body.get("results") if isinstance(answer.body, dict) else None, "content")
