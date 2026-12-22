"""Exa: the outcome rules its rows name that the predicate cannot say."""

from __future__ import annotations

from ...page_text import instagram_mentions, pages_miss
from . import Answer, Request


def _results(answer: Answer) -> object:
    return answer.body.get("results") if isinstance(answer.body, dict) else None


def no_page(request: Request | None, answer: Answer) -> bool:
    """No result carries a usable page: every one is empty in each content type, or is a wall."""
    return pages_miss(_results(answer), "text", "highlights", "summary")


def no_handles(request: Request | None, answer: Answer) -> bool:
    """The results' passages name no Instagram account."""
    results = _results(answer)
    return not isinstance(results, list) or next(instagram_mentions(results), None) is None
