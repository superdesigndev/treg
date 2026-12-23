"""Linkup: the outcome rule its fetch row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """A fetch that brought back no page: its Markdown is missing or empty, or is a wall."""
    markdown = at(answer.body, "markdown")
    return blank(markdown) or wall_page(markdown)
