"""Aviato's plugins (catalog schema v2, section 5): enrichment holds that carry documented riders,
and the bill a found answer settles at. Each row's credits are its `price.rates`."""

from __future__ import annotations

from ...phones import first_usable
from . import Answer, Request


def _truthy(value: object) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() in ("1", "true", "yes"))


def _last(value: object) -> object:
    return value[-1] if isinstance(value, list) and value else None if isinstance(value, list) else value


def _query(request: Request, name: str) -> object:
    return _last(request.query.get(name))


def _body(request: Request) -> dict:
    return request.body if isinstance(request.body, dict) else {}


def _lookups(request: Request) -> list:
    lookups = _body(request).get("lookups")
    return lookups if isinstance(lookups, list) else []


def company_held(request: Request) -> dict[str, int]:
    """One company, and the rescrape rider when `rescrape` is true; nothing for a free preview."""
    if _truthy(_query(request, "preview")):
        return {}
    return {"lookup": 1, **({"rescrape": 1} if _truthy(_query(request, "rescrape")) else {})}


def company_billed(request: Request, answer: Answer) -> dict[str, int] | None:
    """A preview and a 204 are free. A rescrape bills the lookup on any answer object; otherwise a
    found company (a `name`) bills it and a miss is free. None when the answer is not an object."""
    if _truthy(_query(request, "preview")) or answer.status == 204:
        return {"lookup": 0}
    if not isinstance(answer.body, dict):
        return None
    found = _truthy(_query(request, "rescrape")) or answer.body.get("name") is not None
    return {"lookup": int(found)}


def companies_held(request: Request) -> dict[str, int]:
    """Every lookup sent, at least one, and each at the rescrape rider when `rescrape` is true."""
    count = max(1, len(_lookups(request)))
    return {"lookup": count, **({"rescrape": count} if _truthy(_body(request).get("rescrape")) else {})}


def _successful(rows: list) -> int:
    """Aviato bills a bulk row it found: `lookupSuccessful` true. A failed lookup is free."""
    return sum(1 for row in rows if isinstance(row, dict) and row.get("lookupSuccessful") is True)


def companies_billed(request: Request, answer: Answer) -> dict[str, int] | None:
    """Each found company of `companies`; None when the answer carries no such list."""
    rows = answer.body.get("companies") if isinstance(answer.body, dict) else None
    return {"lookup": _successful(rows)} if isinstance(rows, list) else None


def person_held(request: Request) -> dict[str, int]:
    """One person, the email rider for a lookup by `email`, and the rescrape rider when `rescrape`
    is true; nothing for a free preview."""
    if _truthy(_query(request, "preview")):
        return {}
    held = {"lookup": 1}
    if _query(request, "email") not in (None, ""):
        held["email"] = 1
    if _truthy(_query(request, "rescrape")):
        held["rescrape"] = 1
    return held


def person_billed(request: Request, answer: Answer) -> dict[str, int] | None:
    """A preview and a 204 are free. A rescrape bills the lookup and its email rider on any answer
    object; otherwise a found person (a `fullName`) bills them and a miss is free. None when the
    answer is not an object."""
    if _truthy(_query(request, "preview")) or answer.status == 204:
        return {"lookup": 0}
    if not isinstance(answer.body, dict):
        return None
    if not _truthy(_query(request, "rescrape")) and answer.body.get("fullName") is None:
        return {"lookup": 0}
    return {"lookup": 1, **({"email": 1} if _query(request, "email") not in (None, "") else {})}


def people_held(request: Request) -> dict[str, int]:
    """Every lookup sent, at least one, each at the email rider when any lookup is by email and at
    the rescrape rider when `rescrape` is true; nothing for a free preview."""
    body = _body(request)
    if _truthy(body.get("preview")):
        return {}
    lookups = _lookups(request)
    count = max(1, len(lookups))
    held = {"lookup": count}
    if any(isinstance(item, dict) and item.get("email") not in (None, "") for item in lookups):
        held["email"] = count
    if _truthy(body.get("rescrape")):
        held["rescrape"] = count
    return held


def people_billed(request: Request, answer: Answer) -> dict[str, int] | None:
    """A preview is free. Each found row of the bare answer list bills the lookup, and the rescrape
    rider when `rescrape` is true; the email rider is never billed. None when the answer is not a
    list."""
    body = _body(request)
    if _truthy(body.get("preview")):
        return {"lookup": 0}
    if not isinstance(answer.body, list):
        return None
    found = _successful(answer.body)
    return {"lookup": found, **({"rescrape": found} if _truthy(body.get("rescrape")) else {})}


def no_usable_phone(request: Request | None, answer: Answer) -> bool:
    """A phone answer with no number that can be a real one."""
    phones = answer.body.get("phones") if isinstance(answer.body, dict) else None
    rows = phones if isinstance(phones, list) else []
    return first_usable(row.get("phoneNumber") for row in rows if isinstance(row, dict)) is None
