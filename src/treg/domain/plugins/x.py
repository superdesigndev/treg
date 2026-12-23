"""X: how a read of a route the catalog does not list is billed, whatever shape its answer has."""

from __future__ import annotations

from . import Answer, Request


def resources(request: Request, answer: Answer) -> int | None:
    """X bills a read by the resources in `data`: a list by its length, a single object as one, and
    an answer without `data` as none. None when the answer is not a JSON object."""
    if not isinstance(answer.body, dict):
        return None
    data = answer.body.get("data")
    return len(data) if isinstance(data, list) else 1 if data else 0
