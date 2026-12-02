"""Openmart's plugins (catalog schema v2, section 5).

Openmart bills 3 credits per 10 returned records, rounded up to whole credits once per operation:
ceil(0.3 x records) credits, and zero records cost zero. The rows price one whole credit, so each
plugin returns credits. A hold counts the records the request asks for, at most 25 (treg's key
refuses any other count before the hold); a settle counts the records the answer returned."""

from __future__ import annotations

from . import Answer, Request

_PLATFORM_MAX_RECORDS = 25
_CAP_MESSAGE = ("Openmart platform calls require an explicit result count from 1 to 25; "
                "connect your own key for the upstream limit")


def _credits(records: int) -> int:
    return 0 if records <= 0 else (3 * records + 9) // 10


def _whole(value: object) -> int | None:
    return value if type(value) is int else None


def _limit(request: Request) -> int | None:
    body = request.body
    return _whole(body.get("limit")) if isinstance(body, dict) else None


def _page_limit(request: Request) -> int | None:
    body = request.body
    pagination = body.get("pagination") if isinstance(body, dict) else None
    return _whole(pagination.get("limit")) if isinstance(pagination, dict) else None


def _ids(request: Request) -> int | None:
    return len(request.body) if isinstance(request.body, list) else None


def _held(requested: int | None) -> int:
    return _credits(max(1, min(requested or _PLATFORM_MAX_RECORDS, _PLATFORM_MAX_RECORDS)))


def _cap(requested: int | None, parameter: str) -> dict | None:
    if requested is not None and 1 <= requested <= _PLATFORM_MAX_RECORDS:
        return None
    return {"message": _CAP_MESSAGE, "parameter": parameter}


def _non_null(rows: list) -> int:
    return sum(item is not None for item in rows)


def limit_held(request: Request) -> int:
    """Credits held for `body.limit` records (business search, enrich)."""
    return _held(_limit(request))


def page_limit_held(request: Request) -> int:
    """Credits held for `body.pagination.limit` records (brand search)."""
    return _held(_page_limit(request))


def ids_held(request: Request) -> int:
    """Credits held for the IDs the request's JSON array names (record lookups)."""
    return _held(_ids(request))


def limit_capped(request: Request) -> dict | None:
    """treg's key takes an explicit integer `body.limit` from 1 to 25."""
    return _cap(_limit(request), "body.limit")


def page_limit_capped(request: Request) -> dict | None:
    """treg's key takes an explicit integer `body.pagination.limit` from 1 to 25."""
    return _cap(_page_limit(request), "body.pagination.limit")


def ids_capped(request: Request) -> dict | None:
    """treg's key takes a JSON array of 1 to 25 IDs."""
    return _cap(_ids(request), "body")


def records_billed(request: Request, answer: Answer) -> int | None:
    """Business search and enrich: the non-null rows of a bare array or of `data`; None when the
    answer carries neither list."""
    doc = answer.body
    rows = doc if isinstance(doc, list) else doc.get("data") if isinstance(doc, dict) else None
    return _credits(_non_null(rows)) if isinstance(rows, list) else None


def brands_billed(request: Request, answer: Answer) -> int | None:
    """Brand search: the non-null rows of `data`; None without that list."""
    rows = answer.body.get("data") if isinstance(answer.body, dict) else None
    return _credits(_non_null(rows)) if isinstance(rows, list) else None


def lookups_billed(request: Request, answer: Answer) -> int | None:
    """Record lookups: the non-null records of the ID-keyed map; an omitted ID is free. None when
    the answer is not a map."""
    doc = answer.body
    return _credits(_non_null(list(doc.values()))) if isinstance(doc, dict) else None
