"""ScrapeGraphAI: the outcome rule its scrape row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import wall_page
from . import Answer, Request, at, blank


def no_page(request: Request | None, answer: Answer) -> bool:
    """A scrape that brought back no page: its Markdown is missing or empty, or is a wall."""
    pages = at(answer.body, "results", "markdown", "data")
    return wall_page(pages) or blank(at(pages, 0))
