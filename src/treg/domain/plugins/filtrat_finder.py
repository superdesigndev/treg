"""Filtrat Finder's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from . import Answer, Request


def not_found(request: Request | None, answer: Answer) -> bool:
    """No company page: any `status` but `found`."""
    return not isinstance(answer.body, dict) or answer.body.get("status") != "found"
