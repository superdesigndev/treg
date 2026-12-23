"""Valyu: the outcome rule its contents row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import pages_miss
from . import Answer, Request, at


def no_page(request: Request | None, answer: Answer) -> bool:
    """No extracted page is usable: each is empty or a wall."""
    return pages_miss(at(answer.body, "results"), "content")
