"""SE Ranking: the outcome rule its keyword volume row names that the predicate cannot say."""

from __future__ import annotations

from . import Answer, Request, at


def no_keyword_data(request: Request | None, answer: Answer) -> bool:
    """The answer lists its keywords and says of none that it has data for it."""
    rows = answer.body
    return isinstance(rows, list) and not any(at(row, "is_data_found") is True for row in rows)
