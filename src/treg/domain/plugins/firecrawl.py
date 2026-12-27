"""Firecrawl: what its scrape row bills and which scrapes brought back no page."""

from __future__ import annotations

from ...page_text import http_error, pages_miss, wall_page
from . import Answer, Request, at


def _target_refused(answer: Answer) -> bool:
    return http_error(at(answer.body, "data", "metadata", "statusCode"))


def _no_document(answer: Answer) -> bool:
    data = at(answer.body, "data")
    return wall_page(at(data, "markdown")) or pages_miss([data], "markdown", "html", "links")


def no_page(request: Request | None, answer: Answer) -> bool:
    """No document, a wall, or the page the target itself answered with status 400 or above."""
    return _target_refused(answer) or _no_document(answer)


def pages_billed(request: Request | None, answer: Answer) -> int:
    """Firecrawl charges the page a target answered with status 400 or above; an answer with no
    document is free."""
    return int(_target_refused(answer) or not _no_document(answer))
