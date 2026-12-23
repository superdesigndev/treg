"""ContactOut's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

from . import Answer, Request


def profiles_matched(request: Request, answer: Answer) -> int | None:
    """The Hashed Email API bills one email credit per profile that returned a hash, which the
    answer states as `matches_found`; `matches.emails` holds one entry per hash, not per profile.
    None when the answer carries no whole, non-negative count."""
    doc = answer.body
    found = doc.get("matches_found") if isinstance(doc, dict) else None
    if isinstance(found, bool) or not isinstance(found, int) or found < 0:
        return None
    return found


# ContactOut bills one verifier credit per email whose verdict is one of these; unknown and
# disposable verdicts are free.
_BILLED_VERDICTS = frozenset({"valid", "invalid", "accept_all"})


def _results(answer: Answer) -> dict | None:
    data = answer.body.get("data") if isinstance(answer.body, dict) else None
    result = data.get("result") if isinstance(data, dict) else None
    return result if isinstance(result, dict) else None


def verdicts_billed(request: Request, answer: Answer) -> int | None:
    """The bulk verifier's finished job: one credit per email with a billed verdict. None when the
    answer carries no `data.result` object."""
    result = _results(answer)
    if result is None:
        return None
    return sum(1 for verdict in result.values() if verdict in _BILLED_VERDICTS)


def _contact_types(request: Request) -> tuple[str, ...]:
    """The contact types a bulk ContactInfo request asks for: `email_type` (default both email
    types, `none` for neither) and `phone` when `include_phone` is true. A value read neither way
    asks for every type, so the hold covers whatever ContactOut makes of it."""
    body = request.body if isinstance(request.body, dict) else {}
    email_type = body.get("email_type")
    asked = {a.strip().lower() for a in email_type.split(",")} if isinstance(email_type, str) else set()
    if asked != {"none"} and not asked & {"work", "personal"}:
        asked = {"work", "personal"}
    kinds = tuple(f"{kind}_email" for kind in ("work", "personal") if kind in asked)
    phone = body.get("include_phone")
    return kinds + (("phone",) if phone not in (None, False, "false", 0, "0") else ())


def contacts_held(request: Request) -> dict[str, int]:
    """Every profile sent, held at each contact type it asks for."""
    body = request.body if isinstance(request.body, dict) else {}
    profiles = body.get("profiles")
    count = len(profiles) if isinstance(profiles, list) else 0
    return {kind: count for kind in _contact_types(request)}


_FOUND = {"work_email": "work_emails", "personal_email": "personal_emails", "phone": "phones"}


def contacts_found(request: Request, answer: Answer) -> dict[str, int] | None:
    """The finished bulk ContactInfo job: per asked contact type, the profiles that returned at
    least one, as single lookups bill them. A type the request did not ask for is never counted.
    None when the answer carries no `data.result` object."""
    result = _results(answer)
    if result is None:
        return None
    profiles = [p for p in result.values() if isinstance(p, dict)]
    return {kind: sum(1 for p in profiles if isinstance(p.get(_FOUND[kind]), list) and p[_FOUND[kind]])
            for kind in _contact_types(request)}


# Single lookups and search pages on the Starter rate: one search credit per returned profile or
# company where the route bills one, and one credit per contact type a profile returned at least one
# of, for each type the request selects. Each route's rates are its row's `price.rates`.
_TYPES = ("work_email", "personal_email", "phone")
_POST_JOBS = ("person", "search", "domains", "company_search")


def _true(value: object) -> bool:
    return value is True or isinstance(value, str) and value.lower() in ("true", "1")


def _selected(job: str, request: dict) -> tuple[bool, bool, bool]:
    """Whether the request selects a work email, a personal email and a phone."""
    if job == "contact":
        selected = str(request.get("email_type", "personal,work")).split(",")
        return "work" in selected, "personal" in selected, _true(request.get("include_phone"))
    if job == "person":
        included = request.get("include") or []
        if not isinstance(included, (list, str)):
            return True, True, True
        return tuple(kind in included for kind in _TYPES)
    if job in ("search", "decision"):
        return (_true(request.get("reveal_info")),) * 3
    if job == "linkedin":
        return (not _true(request.get("profile_only")),) * 3
    if job == "email":
        return request.get("include") == "work_email", True, True
    return False, False, False


def _bills_search(job: str, request: dict) -> bool:
    return job in ("search", "decision", "person") or (job == "linkedin" and _true(request.get("profile_only")))


def _held_request(request: Request) -> dict:
    """What a hold reads: a JSON object body, else the query (its last value for a repeated name)."""
    body = request.body
    if isinstance(body, dict) and body:
        return body
    if body not in (None, {}, [], "", 0, False):
        return {}
    return {name: value[-1] if isinstance(value, list) else value for name, value in request.query.items()}


def _held(job: str, request: Request) -> dict[str, int]:
    """Every row the request can return, at the search rate where the route bills one and at each
    contact type it selects. A page size that is not a whole number from 1 to 25 holds 25."""
    asked = _held_request(request)
    if job == "domains":
        domains = asked.get("domains")
        rows = max(1, min(30, len(domains) if isinstance(domains, list) else 30))
    elif job in ("search", "decision", "company_search"):
        size = asked.get("page_size", 25) if job == "search" else 25
        rows = size if isinstance(size, int) and not isinstance(size, bool) and 1 <= size <= 25 else 25
    else:
        rows = 1
    held = {kind: rows for kind, selected in zip(_TYPES, _selected(job, asked)) if selected}
    if job in ("domains", "company_search") or _bills_search(job, asked):
        held["search"] = rows
    return held


def _rows(doc: dict, name: str) -> list[dict] | None:
    value = doc.get(name)
    values = value.values() if isinstance(value, dict) else value if isinstance(value, list) else None
    return None if values is None else [v for v in values if isinstance(v, dict) and v]


def _present(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_present(v) for v in value)
    return False


def _hit(contacts: dict, *names: str) -> bool:
    return any(_present(contacts.get(name)) for name in names)


_PAGES = ("search", "decision", "company_search", "domains")


def _found(job: str, request: Request, answer: Answer) -> dict[str, int]:
    """The bill of an answer: nothing for a single lookup's 204 or for an answer that does not say
    `status_code` 200; else a search credit per returned row where the route bills one, and per row
    each selected contact type it returned. A submitted email echoed back is not a revealed personal
    email."""
    doc = answer.body
    if (answer.status == 204 and job not in _PAGES) or not isinstance(doc, dict) or doc.get("status_code") != 200:
        return {}
    asked = request.body if job in _POST_JOBS else request.query
    asked = asked if isinstance(asked, dict) else {}
    if job in ("company_search", "domains"):
        rows = _rows(doc, "companies")
        return {} if rows is None else {"search": len(rows)}
    if job in ("search", "decision"):
        rows = _rows(doc, "profiles")
        if rows is None:
            return {}
    else:
        profile = doc.get("profile")
        if not isinstance(profile, dict) or not profile:
            return {}
        rows = [profile]
    found = {"search": len(rows)} if _bills_search(job, asked) else {}
    selected = _selected(job, asked)
    for row in rows:
        contacts = row.get("contact_info") if job in ("search", "decision") else row
        if not isinstance(contacts, dict):
            continue
        personal = _hit(contacts, "personal_email", "personal_emails")
        if job in ("person", "email") and isinstance(contacts.get("email"), str) \
                and contacts.get("email") != asked.get("email"):
            personal = personal or _hit(contacts, "email")
        hits = (_hit(contacts, "work_email", "work_emails", "workEmail"), personal, _hit(contacts, "phone", "phones"))
        for kind, hit, allowed in zip(_TYPES, hits, selected):
            if hit and allowed:
                found[kind] = found.get(kind, 0) + 1
    return found


def search_held(request: Request) -> dict[str, int]:
    """People search: each profile of the page size asked for, at each contact type a reveal selects."""
    return _held("search", request)


def search_found(request: Request, answer: Answer) -> dict[str, int]:
    """People search: each returned profile, and the contacts a reveal returned on it."""
    return _found("search", request, answer)


def decision_held(request: Request) -> dict[str, int]:
    """Decision makers: a 25-profile page, at each contact type a reveal selects."""
    return _held("decision", request)


def decision_found(request: Request, answer: Answer) -> dict[str, int]:
    """Decision makers: each returned profile, and the contacts a reveal returned on it."""
    return _found("decision", request, answer)


def companies_held(request: Request) -> dict[str, int]:
    """Company search: a 25-company page."""
    return _held("company_search", request)


def companies_found(request: Request, answer: Answer) -> dict[str, int]:
    """Company search: each returned company."""
    return _found("company_search", request, answer)


def domains_held(request: Request) -> dict[str, int]:
    """Domain enrichment: each domain sent, at most 30, or 30 when `domains` is not a list."""
    return _held("domains", request)


def domains_found(request: Request, answer: Answer) -> dict[str, int]:
    """Domain enrichment: each company found."""
    return _found("domains", request, answer)


def contact_held(request: Request) -> dict[str, int]:
    """Contact info from a LinkedIn URL: each contact type `email_type` and `include_phone` select."""
    return _held("contact", request)


def contact_found(request: Request, answer: Answer) -> dict[str, int]:
    """Contact info from a LinkedIn URL: each selected type the profile returned."""
    return _found("contact", request, answer)


def linkedin_held(request: Request) -> dict[str, int]:
    """LinkedIn enrichment: the profile alone with `profile_only`, else every contact type."""
    return _held("linkedin", request)


def linkedin_found(request: Request, answer: Answer) -> dict[str, int]:
    """LinkedIn enrichment: the profile with `profile_only`, else each contact type it returned."""
    return _found("linkedin", request, answer)


def person_held(request: Request) -> dict[str, int]:
    """Person enrichment: the profile and each contact type `include` names."""
    return _held("person", request)


def person_found(request: Request, answer: Answer) -> dict[str, int]:
    """Person enrichment: a found profile and each included contact type it returned."""
    return _found("person", request, answer)


def email_held(request: Request) -> dict[str, int]:
    """Email enrichment: a personal email and a phone, and a work email when `include` asks."""
    return _held("email", request)


def email_found(request: Request, answer: Answer) -> dict[str, int]:
    """Email enrichment: each contact type the profile returned that the request selects."""
    return _found("email", request, answer)


def _checked_request(request: Request) -> dict:
    """What a treg's-key check reads: the JSON object body when the request has one, else the query
    (its last value for a repeated name)."""
    if request.body is not None:
        return request.body if isinstance(request.body, dict) else {}
    return {name: value[-1] if isinstance(value, list) else value for name, value in request.query.items()}


def _page_size(request: Request) -> dict | None:
    size = _checked_request(request).get("page_size")
    if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= 25:
        return {"message": "Specify page_size from 1 to 25; each result reserves up to $0.67.",
                "parameter": "page_size"}
    return None


def _fixed(request: Request, **expected: object) -> dict | None:
    """Treg's key serves a ContactOut route only with the selectors it is split on: each must equal
    its value, a boolean also as the text `true` or `false` in any case."""
    asked = _checked_request(request)
    for name, value in expected.items():
        actual = asked.get(name)
        if isinstance(value, bool) and isinstance(actual, str) and actual.lower() in ("true", "false"):
            actual = actual.lower() == "true"
        if actual != value:
            return {"message": f"This tool requires {name}={value!r}; use the matching catalog tool.",
                    "parameter": name, "expected": value}
    return None


def no_reveal(request: Request) -> dict | None:
    """Search without a reveal: `reveal_info` false."""
    return _fixed(request, reveal_info=False)


def reveal(request: Request) -> dict | None:
    """Decision makers with a reveal: `reveal_info` true."""
    return _fixed(request, reveal_info=True)


def revealing_page(request: Request) -> dict | None:
    """Search with a reveal names its page size, a whole number from 1 to 25, since each profile on
    the page holds every contact type, and sends `reveal_info` true."""
    return _page_size(request) or _fixed(request, reveal_info=True)


def work_email(request: Request) -> dict | None:
    """Contact info for a work email: `email_type` work."""
    return _fixed(request, email_type="work")


def personal_email(request: Request) -> dict | None:
    """Contact info for a personal email: `email_type` personal."""
    return _fixed(request, email_type="personal")


def phone_only(request: Request) -> dict | None:
    """Contact info for a phone alone: `email_type` none and `include_phone` true."""
    return _fixed(request, email_type="none", include_phone=True)


def include_work_email(request: Request) -> dict | None:
    """Enrichment that reveals a work email: `include` is exactly `[work_email]`."""
    return _fixed(request, include=["work_email"])


def include_personal_email(request: Request) -> dict | None:
    """Enrichment that reveals a personal email: `include` is exactly `[personal_email]`."""
    return _fixed(request, include=["personal_email"])


def _companies(answer: Answer) -> list | None:
    companies = answer.body.get("companies") if isinstance(answer.body, dict) else None
    return list(companies.values()) if isinstance(companies, dict) else companies if isinstance(companies, list) else None


def no_companies(request: Request | None, answer: Answer) -> bool:
    """Company search found nothing: the answer carries no `companies` list or object."""
    return _companies(answer) is None


def no_company_name(request: Request | None, answer: Answer) -> bool:
    """Domain enrichment found nothing: the first company of `companies` has no name."""
    rows = _companies(answer)
    first = rows[0] if rows else None
    return not isinstance(first, dict) or first.get("name") is None
