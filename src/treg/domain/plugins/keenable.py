"""Keenable: the outcome rule its fetch row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """A fetch that brought back no page: its content is missing or empty, or the answer is a wall."""
    return blank(at(answer.body, "content")) or wall_page(answer.body)
