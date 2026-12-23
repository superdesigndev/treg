"""SE Ranking: the outcome rule of its keyword volume row and the cost of its ranked keywords row."""

from __future__ import annotations

from . import Answer, Request, at


def no_keyword_data(request: Request | None, answer: Answer) -> bool:
    """The answer lists its keywords and says of none that it has data for it."""
    rows = answer.body
    return isinstance(rows, list) and not any(at(row, "is_data_found") is True for row in rows)


def ranked_keywords_held(request: Request) -> dict[str, int]:
    """Ranked keywords: one request, or each keyword of the page when `year` and `month` ask for a
    past month. `limit` is 100 when missing or unreadable, and the vendor caps it at 1,000."""
    if not (request.query.get("year") and request.query.get("month")):
        return {"request": 1}
    asked = str(request.query.get("limit") or "")
    limit = int(asked[:9]) if asked.isascii() and asked.isdigit() else 100
    return {"keyword": max(1, min(limit, 1000))}


def ranked_keywords_found(request: Request, answer: Answer) -> dict[str, int]:
    """Ranked keywords: each keyword of a past month, else one request. A year and month that are not
    past return the current snapshot, whose rows alone carry `prev_pos`."""
    rows = answer.body
    if "request" in ranked_keywords_held(request) or not isinstance(rows, list):
        return {"request": 1}
    if any(isinstance(row, dict) and "prev_pos" in row for row in rows):
        return {"request": 1}
    return {"keyword": len(rows)}
