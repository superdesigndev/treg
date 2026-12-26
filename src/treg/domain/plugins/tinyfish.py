"""TinyFish: the outcome rule its fetch row names that the predicate cannot say."""

from __future__ import annotations

from ...page_text import pages_miss
from . import Answer, Request, at


def no_page(request: Request | None, answer: Answer) -> bool:
    """No fetched page is usable: each is empty, a wall, or a redirect to the site's home page."""
    return pages_miss(at(answer.body, "results"), "text", "url->final_url")
