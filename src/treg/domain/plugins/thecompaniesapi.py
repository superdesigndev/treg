"""TheCompaniesAPI: the count its company search bills."""

from __future__ import annotations

from . import Answer, Request, rows_billed


def companies_returned(request: Request, answer: Answer) -> int | None:
    rows = answer.body.get("companies") if isinstance(answer.body, dict) else None
    return rows_billed(rows, request.query.get("size"))
