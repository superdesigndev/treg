"""Enrichlayer: the shared-key request checks and the row counts its rows name."""

from __future__ import annotations

from . import Answer, Request, rows_billed

_MESSAGE = ("Enrichlayer shared-key calls require a bounded, priced request; connect your own key for "
            "other options.")
# Options Enrichlayer bills on top of a lookup's own price, on any row that declares them.
_EXTRAS = (
    "acquisitions", "at_date", "boolean_role_search", "categories", "country", "enrich_profile",
    "enrich_profiles", "estimated_employee_count", "exit_data", "extra", "facebook_profile_id",
    "funding_data", "github_profile_id", "inferred_salary", "live_fetch", "lookup_depth",
    "personal_contact_number", "personal_email", "resolve_numeric_id", "role_search",
    "similarity_checks", "sort_by", "twitter_profile_id")
_PRICED = {
    "enrich_profiles": ("skip", "enrich"),
    "use_cache": ("if-present", "if-recent"),
    "email_validation": ("none", "fast", "precise"),
}


def _refused(name: str) -> dict:
    return {"parameter": name, "message": _MESSAGE}


def base_options(request: Request) -> dict | None:
    """Refuse the options billed on top of a lookup, and a cache choice other than the free one."""
    for name in _EXTRAS:
        if name in request.query:
            return _refused(name)
    return None if request.query.get("use_cache", "if-present") == "if-present" else _refused("use_cache")


def known_options(request: Request) -> dict | None:
    """Refuse a value the row's price table does not list for an option that changes the price."""
    for name, values in _PRICED.items():
        if name in request.query and request.query[name] not in values:
            return _refused(name)
    return None


def _listed(request: Request, answer: Answer, name: str) -> int | None:
    rows = answer.body.get(name) if isinstance(answer.body, dict) else None
    return rows_billed(rows, request.query.get("page_size"))


def results_returned(request: Request, answer: Answer) -> int | None:
    return _listed(request, answer, "results")


def employees_returned(request: Request, answer: Answer) -> int | None:
    return _listed(request, answer, "employees")


def numbers_returned(request: Request, answer: Answer) -> int | None:
    return _listed(request, answer, "numbers")


def emails_found(request: Request, answer: Answer) -> int | None:
    """Every address found, which includes those precise validation then judged invalid."""
    body = answer.body if isinstance(answer.body, dict) else {}
    found, invalid = body.get("emails"), body.get("invalid_emails") or []
    if not isinstance(found, list) or not isinstance(invalid, list):
        return None
    return rows_billed(found + invalid, request.query.get("page_size"))
