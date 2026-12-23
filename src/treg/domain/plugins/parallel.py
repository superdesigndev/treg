"""Parallel: the outcome rule its extract row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """A single page that is empty or a wall; for several, an empty usage list (none was read)."""
    results = at(answer.body, "results")
    if at(results, 1) is not None:
        return at(answer.body, "usage") == []
    page = at(results, 0)
    return wall_page(at(page, "full_content")) or (blank(at(page, "full_content"))
                                                   and blank(at(page, "excerpts")))
