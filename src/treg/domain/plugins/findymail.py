"""Findymail's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

import re

from . import Answer, Request, rows_billed

_EMAIL = re.compile(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+")


def employees_returned(request: Request, answer: Answer) -> int | None:
    """The contacts listed, never more than `count`, which Findymail reads as 1 when absent."""
    count = request.body.get("count") if isinstance(request.body, dict) else None
    return rows_billed(answer.body, 1 if count is None else count)


def finder_unanswered(request: Request | None, answer: Answer) -> bool:
    """A JSON answer from the name finder that is neither an address in `contact.email` nor a null
    contact or address: an error envelope, a missing field, or a value that is not an address."""
    doc = answer.body
    if doc is None:
        return False
    if not isinstance(doc, dict) or doc.get("error") or doc.get("errors") or "contact" not in doc:
        return True
    contact = doc["contact"]
    if contact is None:
        return False
    if not isinstance(contact, dict) or "email" not in contact:
        return True
    email = contact["email"]
    return email is not None and not (isinstance(email, str) and _EMAIL.fullmatch(email))
