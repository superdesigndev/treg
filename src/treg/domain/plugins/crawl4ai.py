"""Crawl4AI: the outcome rule its scrape row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import wall_page
from . import Answer, Request


def no_page(request: Request | None, answer: Answer) -> bool:
    """A scrape that brought back no page: `text_len`, or the Markdown when the length is missing, is
    zero or empty, or the Markdown is a captcha, bot check, login or cookie wall (`wall_page`)."""
    body = answer.body if isinstance(answer.body, dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    markdown = data.get("markdown")
    if wall_page(markdown):
        return True
    text = next((v for v in (data.get("text_len"), markdown) if v not in (None, "", [])), 0)
    return text == 0
