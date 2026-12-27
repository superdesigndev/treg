"""Tomba's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from ...free_mail import email_domain
from . import Answer, Request

_PAGE = 10  # addresses per credit of a domain search


def page_credits(request: Request) -> int:
    """A domain search's credits: one per ten addresses asked for, ten without a `limit`."""
    limit = str(request.query.get("limit") or "").strip()
    size = int(limit[:9]) if limit.isascii() and limit.isdigit() else _PAGE
    return max(1, -(-size // _PAGE))


def page_billed(request: Request, answer: Answer) -> int | None:
    """An empty page is free; any other costs its whole page size, however few addresses it holds.
    None when the answer carries no address list or no page size."""
    doc = answer.body if isinstance(answer.body, dict) else {}
    data, meta = doc.get("data"), doc.get("meta")
    emails = data.get("emails") if isinstance(data, dict) else None
    if not isinstance(emails, list):
        return None
    if not emails:
        return 0
    size = meta.get("pageSize") if isinstance(meta, dict) else None
    return -(-size // _PAGE) if type(size) is int and size > 0 else None


def no_work_email(request: Request | None, answer: Answer) -> bool:
    """No address at a company's own domain: none returned, or one at a free mailbox."""
    data = answer.body.get("data") if isinstance(answer.body, dict) else None
    return email_domain(data.get("email") if isinstance(data, dict) else None) is None
