"""Search1API: the outcome rule its crawl row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import error_page, wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """A crawl that brought back no page: its content is missing or empty, a wall, or the target's
    own error document."""
    content = at(answer.body, "results", "content")
    return blank(content) or wall_page(content) or error_page(content)
