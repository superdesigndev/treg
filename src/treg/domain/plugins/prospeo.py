"""Prospeo: the outcome rule its company lookup names."""

from __future__ import annotations

from . import Answer, Request


def no_company(request: Request | None, answer: Answer) -> bool:
    """The answer holds no company record."""
    company = answer.body.get("company") if isinstance(answer.body, dict) else None
    return not isinstance(company, dict) or not company
