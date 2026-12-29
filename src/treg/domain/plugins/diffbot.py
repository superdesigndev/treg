"""Diffbot's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from . import Answer, Request

_DOCUMENT_MAX = 100_000  # characters Diffbot reads of one document


def _content(request: Request) -> str | None:
    body = request.body if isinstance(request.body, dict) else {}
    content = body.get("content")
    return content if isinstance(content, str) and content else None


def text_characters(request: Request) -> int:
    """The characters of the text sent; a page to fetch (`url`) holds the longest document."""
    content = _content(request)
    return len(content) if content is not None else _DOCUMENT_MAX


def text_billed(request: Request, answer: Answer) -> int:
    """The characters of the text sent. Diffbot reports no length for a page it fetched, so that
    page counts as one character: the first block."""
    content = _content(request)
    return len(content) if content is not None else 1
