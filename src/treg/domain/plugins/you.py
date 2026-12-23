"""You.com: the outcome rule its contents row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import pages_miss, wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """No page is usable: a single one is empty or a wall, or every one of several is."""
    pages = answer.body
    if at(pages, 1) is not None:
        return pages_miss(pages, "markdown", "html")
    page = at(pages, 0)
    return (blank(at(page, "markdown")) and blank(at(page, "html"))) or wall_page(pages)
