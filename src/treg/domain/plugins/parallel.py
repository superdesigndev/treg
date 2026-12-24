"""Parallel: the outcome rule its extract row names, and the request check of its research row."""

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


def no_paid_sources(request: Request) -> dict | None:
    """Refuse a research run that turns on data partners Parallel bills per lookup, beside the run's
    price; a list Parallel does not publish today is refused with them."""
    asked = at(request.body, "advanced_settings", "data_sources")
    if blank(asked) or (isinstance(asked, dict)
                        and all(name in ("free", "excluded") or blank(lists) for name, lists in asked.items())):
        return None
    return {"parameter": "body.advanced_settings.data_sources",
            "expected": "free and excluded lists only",
            "message": "Parallel bills pay-per-use data sources per lookup on top of the run; "
                       "connect your own key to use them"}
