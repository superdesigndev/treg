"""Octen: the hold, the settled usage and the request check of its rows. A search bills its call (or
each generated subquery) and each full-content result beyond ten; an extract bills each page read, by
the mode it was read in."""

from __future__ import annotations

from collections.abc import Iterator

from ...page_text import pages_miss
from . import Answer, Request, at


def _count(value: object, default: int, maximum: int) -> int:
    return value if type(value) is int and 1 <= value <= maximum else default


def _extras(options: object, count: int) -> int:
    return max(0, count - 10) if at(options, "full_content", "enable") is True else 0


def _news_count(body: object) -> int:
    count = _count(at(body, "count"), 5, 100)
    if at(body, "subjects", "enable") is not False:
        count += _count(at(body, "subjects", "count"), 2, 5) * _count(
            at(body, "subjects", "max_sub_news"), 5, 20)
    return count


def search_held(request: Request) -> dict[str, int]:
    count = _count(at(request.body, "count"), 5, 100)
    return {"call": 1, "full_content_extra": _extras(request.body, count)}


def news_held(request: Request) -> dict[str, int]:
    return {"call": 1, "full_content_extra": _extras(request.body, _news_count(request.body))}


def broad_held(request: Request) -> dict[str, int]:
    queries = _count(at(request.body, "max_queries"), 5, 30)
    options = at(request.body, "search_options")
    extras = _extras(options, _count(at(options, "count"), 5, 100))
    return {"subquery": queries, "full_content_extra": queries * extras}


def extract_held(request: Request) -> dict[str, int]:
    """Every page in the dearer mode: `auto` may resolve to it."""
    urls = at(request.body, "urls")
    return {"advanced": len(urls) if isinstance(urls, list) and 1 <= len(urls) <= 20 else 20}


def _usage(answer: Answer, *steps: str) -> int | None:
    value = at(answer.body, "meta", "usage", *steps)
    return value if type(value) is int and value >= 0 else None


def _refused(answer: Answer) -> bool:
    """Octen's own failure code on a 200: nothing was run, nothing is billed."""
    code = at(answer.body, "code")
    return type(code) is int and code != 0


def _searched(answer: Answer, unit: str, count: int | None, held: dict[str, int]) -> dict | None:
    """What a search used, never more than the request allows; None (the hold) when the answer does
    not say, or reports more calls or subqueries than the request asked for."""
    if _refused(answer):
        return {}
    extras = _usage(answer, "full_content_extra_count")
    if at(answer.body, "code") != 0 or extras is None or count is None or count > held[unit]:
        return None
    return {unit: count, "full_content_extra": min(extras, held["full_content_extra"])}


def search_used(request: Request, answer: Answer) -> dict | None:
    return _searched(answer, "call", 1, search_held(request))


def news_used(request: Request, answer: Answer) -> dict | None:
    return _searched(answer, "call", 1, news_held(request))


def broad_used(request: Request, answer: Answer) -> dict | None:
    return _searched(answer, "subquery", _usage(answer, "num_search_queries"), broad_held(request))


def extract_used(request: Request, answer: Answer) -> dict | None:
    if _refused(answer) or answer.status == 204:
        return {}
    standard = _usage(answer, "successful_by_mode", "standard_urls")
    advanced = _usage(answer, "successful_by_mode", "advanced_urls")
    urls = at(request.body, "urls")
    if (at(answer.body, "code") != 0 or standard is None or advanced is None or not isinstance(urls, list)
            or standard + advanced != _usage(answer, "successful_urls") or standard + advanced > len(urls)):
        return None
    return {"standard": standard, "advanced": advanced}


def no_page(request: Request | None, answer: Answer) -> bool:
    """No extracted page is usable: each is empty or a wall."""
    return pages_miss(at(answer.body, "data", "results"), "full_content", "highlights")


def _whole(options: dict, name: str, default: int, maximum: int) -> bool:
    value = options.get(name, default)
    return type(value) is int and 1 <= value <= maximum


def _unbounded_options(options: dict, prefix: str) -> Iterator[str]:
    if not _whole(options, "count", 5, 100):
        yield prefix + "count"
    full = options.get("full_content", {})
    if not isinstance(full, dict) or type(full.get("enable", False)) is not bool:
        yield prefix + "full_content"


def _unbounded_search(body: dict) -> Iterator[str]:
    yield from _unbounded_options(body, "body.")


def _unbounded_news(body: dict) -> Iterator[str]:
    yield from _unbounded_options(body, "body.")
    subjects = body.get("subjects", {})
    if not isinstance(subjects, dict) or type(subjects.get("enable", True)) is not bool:
        yield "body.subjects"
        return
    for name, default, maximum in (("count", 2, 5), ("max_sub_news", 5, 20)):
        if not _whole(subjects, name, default, maximum):
            yield "body.subjects." + name


def _unbounded_broad(body: dict) -> Iterator[str]:
    if not _whole(body, "max_queries", 5, 30):
        yield "body.max_queries"
    options = body.get("search_options", {})
    if not isinstance(options, dict):
        yield "body.search_options"
        return
    yield from _unbounded_options(options, "body.search_options.")


def _refusal(parameter: str | None) -> dict | None:
    return None if parameter is None else {
        "message": "Octen platform calls require a bounded request; connect your own key for the "
                   "upstream range",
        "parameter": parameter}


def _bounded_query(request: Request, unbounded) -> dict | None:
    body = request.body
    if not isinstance(body, dict):
        return _refusal("body")
    if not isinstance(body.get("query"), str) or not body["query"].strip():
        return _refusal("body.query")
    return _refusal(next(unbounded(body), None))


def search_bounded(request: Request) -> dict | None:
    return _bounded_query(request, _unbounded_search)


def news_bounded(request: Request) -> dict | None:
    return _bounded_query(request, _unbounded_news)


def broad_bounded(request: Request) -> dict | None:
    return _bounded_query(request, _unbounded_broad)


def extract_bounded(request: Request) -> dict | None:
    body = request.body
    if not isinstance(body, dict):
        return _refusal("body")
    urls = body.get("urls")
    if (not isinstance(urls, list) or not 1 <= len(urls) <= 20
            or any(not isinstance(url, str) or not url for url in urls)):
        return _refusal("body.urls")
    return _refusal(None if body.get("mode", "standard") in ("standard", "advanced", "auto") else "body.mode")
