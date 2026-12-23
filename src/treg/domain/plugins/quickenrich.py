"""QuickEnrich: the misses its rows name, and the credits a result page costs."""

from __future__ import annotations

from . import Answer, Request

_BLANK = ("", "n/a", "null", "none")   # QuickEnrich writes these words where it holds no value


def _has(record: object, *names: str) -> bool:
    return isinstance(record, dict) and any(
        isinstance(value := record.get(name), str) and value.strip().lower() not in _BLANK for name in names)


def _data(answer: Answer) -> object:
    return answer.body.get("data") if isinstance(answer.body, dict) else None


def no_email(request: Request | None, answer: Answer) -> bool:
    return not _has(_data(answer), "email")


def no_phone(request: Request | None, answer: Answer) -> bool:
    return not _has(_data(answer), "employee_phone")


def no_name(request: Request | None, answer: Answer) -> bool:
    return not _has(_data(answer), "first_name", "last_name")


def _reported(answer: Answer) -> int | None:
    """`meta.credits_used`, QuickEnrich's own whole-credit count, zero under a plan waiver."""
    meta = answer.body.get("meta") if isinstance(answer.body, dict) else None
    credits = meta.get("credits_used") if isinstance(meta, dict) else None
    return credits if type(credits) is int and credits >= 0 else None


def email_credits(request: Request, answer: Answer) -> int | None:
    """QuickEnrich takes a credit for a phone-only answer too; an email search pays for an email."""
    return 0 if no_email(request, answer) else _reported(answer)


def _page(answer: Answer) -> list[dict] | None:
    rows = _data(answer)
    return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None


def domain_credits_held(request: Request) -> int:
    """A title search bills each contactable person on its fixed page of 20; any other page bills one."""
    return 20 if request.query.get("title") else 1


def domain_credits(request: Request, answer: Answer) -> int | None:
    if (credits := _reported(answer)) is not None:
        return credits
    if (rows := _page(answer)) is None:
        return None
    if request.query.get("title"):
        return sum(_has(row, "email", "employee_phone") for row in rows)
    return 1 if rows else 0


def company_credits(request: Request, answer: Answer) -> int | None:
    if (credits := _reported(answer)) is not None:
        return credits
    rows = _page(answer)
    return None if rows is None else len(rows)
