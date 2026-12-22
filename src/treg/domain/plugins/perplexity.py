"""Perplexity: the outcome rule its answer rows name that the predicate cannot say."""

from __future__ import annotations

from ...page_text import assistant_text_block
from . import Answer, Request, at


def no_answer(request: Request | None, answer: Answer) -> bool:
    """No assistant message carries answer text, whatever searches the response lists."""
    return assistant_text_block(at(answer.body, "output")) is None
