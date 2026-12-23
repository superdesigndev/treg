"""LeadOcean's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from ...phones import off_plan
from . import Answer, Request, rows_billed


def _data(answer: Answer) -> dict:
    data = answer.body.get("data") if isinstance(answer.body, dict) else None
    return data if isinstance(data, dict) else {}


def people_returned(request: Request, answer: Answer) -> int | None:
    rows = answer.body.get("data") if isinstance(answer.body, dict) else None
    return rows_billed(rows, request.query.get("limit"))


def unverified_email(request: Request | None, answer: Answer) -> bool:
    """A work email answer whose `status` is not `verified` is no address found."""
    return _data(answer).get("status") != "verified"


def no_usable_phone(request: Request | None, answer: Answer) -> bool:
    """No best number, or one that cannot be a subscriber line."""
    best = _data(answer).get("best")
    phone = best.get("phone") if isinstance(best, dict) else None
    return phone is None or off_plan(phone)
