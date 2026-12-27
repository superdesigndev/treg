"""Serper: the outcome rule its extract row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import error_page, wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """An extraction that brought back no page: its text is missing or empty, or the answer is a wall
    or the target's own error document."""
    return blank(at(answer.body, "text")) or wall_page(answer.body) or error_page(answer.body)
