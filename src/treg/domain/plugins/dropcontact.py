"""Dropcontact's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from . import Answer, Request


def _email_sent(request: Request | None) -> bool:
    body = request.body if request is not None and isinstance(request.body, dict) else {}
    rows = body.get("data")
    return isinstance(rows, list) and bool(rows) and isinstance(rows[0], dict) and bool(rows[0].get("email"))


def no_email(request: Request | None, answer: Answer) -> bool:
    """The one record came back without an address, which Dropcontact refunds; a record sent with an
    address to verify is charged either way."""
    rows = answer.body.get("data") if isinstance(answer.body, dict) else None
    row = rows[0] if isinstance(rows, list) and rows else None
    emails = row.get("email") if isinstance(row, dict) else None
    first = emails[0] if isinstance(emails, list) and emails else None
    return not (isinstance(first, dict) and first.get("email")) and not _email_sent(request)
