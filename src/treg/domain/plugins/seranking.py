"""SE Ranking: the outcome rule of its keyword volume row and the cost of its ranked keywords row."""

from __future__ import annotations

from email.utils import parsedate_to_datetime

from . import Answer, Request, at


def no_keyword_data(request: Request | None, answer: Answer) -> bool:
    """The answer lists its keywords and says of none that it has data for it."""
    rows = answer.body
    return isinstance(rows, list) and not any(at(row, "is_data_found") is True for row in rows)


def ranked_keywords_held(request: Request) -> dict[str, int]:
    """Ranked keywords: one request, or each keyword of the page when `year` and `month` ask for a
    past month, at least the request's price: a month that turns out current bills that. `limit` is
    100 when missing or unreadable, and the vendor caps it at 1,000."""
    if not (request.query.get("year") and request.query.get("month")):
        return {"request": 1}
    asked = str(request.query.get("limit") or "")
    limit = int(asked[:9]) if asked.isascii() and asked.isdigit() else 100
    return {"keyword": max(20, min(limit, 1000))}


def ranked_keywords_found(request: Request, answer: Answer) -> dict[str, int]:
    """Ranked keywords: each keyword of a past month, else one request. The vendor answers the current
    month or a later one with the current snapshot, so the answer's own `Date` says which it was."""
    rows = answer.body
    if "request" in ranked_keywords_held(request) or not isinstance(rows, list):
        return {"request": 1}
    try:
        now = parsedate_to_datetime(answer.headers.get("date") or "")
        if (int(str(request.query["year"])), int(str(request.query["month"]))) >= (now.year, now.month):
            return {"request": 1}
    except ValueError:  # no readable date or month: billed as the past month the request names
        pass
    return {"keyword": len(rows)}
