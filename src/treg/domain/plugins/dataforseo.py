"""DataForSEO: the billed units a request asks for, read from the task array its routes take."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace

from . import Request

_LIMIT_DEFAULT, _LIMIT_MAX = 100, 1000
_RELATED = {0: 1, 1: 9, 2: 73, 3: 585, 4: 4681}
_OPERATOR = re.compile(r"\b(?:allinanchor|allintext|allintitle|allinurl|cache|define|definition|filetype|id|inanchor"
                       r"|info|intext|intitle|inurl|link|site):", re.IGNORECASE)
_OPERATOR_TIMES = 5
_SERP_RESULTS, _SERP_DEPTH_MAX, _CRAWL_PAGES_MAX = 10, 200, 100
_SERP_EXTRAS = ("calculate_rectangles", "load_async_ai_overview", "resolve_poisoned_results",
                "people_also_ask_click_depth")
_WEB_MODE = re.compile(r"\budm=(?:web|14)\b")


def _tasks(request: Request) -> list[dict]:
    body = request.body
    tasks = body if isinstance(body, list) else [body]
    return [task for task in tasks if isinstance(task, dict)]


def _whole(value: object, default: int, top: int) -> int:
    """A count from 1 to the maximum, the default when absent, and the maximum for anything else."""
    if value is None:
        return default
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 9:
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= top:
        return value
    return top


def _live_task(request: Request) -> dict:
    """The one task a live route bills."""
    return next(iter(_tasks(request)), {})


def _priority_times(task: dict) -> int:
    return 2 if task.get("priority") in (2, "2") else 1


def _blocks(task: dict, size: int, default: int, top: int) -> int:
    """The blocks of `size` results a task's `depth` starts."""
    return -(-_whole(task.get("depth"), default, top) // size)


def _labs(task: dict, items: int) -> dict[str, int]:
    """`include_clickstream_data` doubles the whole charge, the base included."""
    times = 2 if task.get("include_clickstream_data") in (True, "true") else 1
    return {"units": items * times, "base": times}


def limit_held(request: Request) -> dict[str, int]:
    """Items held for a live route billed per returned item: the `limit` of its task."""
    task = _live_task(request)
    return _labs(task, _whole(task.get("limit"), _LIMIT_DEFAULT, _LIMIT_MAX))


def ideas_held(request: Request) -> dict[str, int]:
    """`limit_held` for keyword ideas, which returns 700 when `limit` is left out."""
    task = _live_task(request)
    return _labs(task, _whole(task.get("limit"), 700, _LIMIT_MAX))


def related_held(request: Request) -> dict[str, int]:
    """`limit_held` for related keywords, where `depth` also bounds what a call can return."""
    task = _live_task(request)
    limit = _whole(task.get("limit"), _LIMIT_DEFAULT, _LIMIT_MAX)
    level = 1 if task.get("depth") is None else task["depth"]
    found = next((most for at, most in _RELATED.items() if level in (at, str(at))), _LIMIT_MAX)
    return _labs(task, min(limit, found))


def domains_held(request: Request) -> int:
    """Domains held for a technologies search: its `limit`, up to 10000."""
    return _whole(_live_task(request).get("limit"), _LIMIT_DEFAULT, 10_000)


def keywords_held(request: Request) -> dict[str, int]:
    """Keywords held for a route billed per keyword sent."""
    task = _live_task(request)
    sent = task.get("keywords")
    return _labs(task, max(1, len(sent)) if isinstance(sent, list) else 1)


def serp_held(request: Request) -> int:
    """Pages held for a search billed per page of 10 results, over every task sent: `depth` in
    pages, at most `max_crawl_pages`; 5 times over with a search operator in the keyword; one page
    more for each paid extra; twice over at `priority` 2."""
    held = 0
    for task in _tasks(request) or [{}]:
        pages = _blocks(task, _SERP_RESULTS, _SERP_RESULTS, _SERP_DEPTH_MAX)
        if (crawl := task.get("max_crawl_pages")) is not None:
            crawl = _whole(crawl, 1, _CRAWL_PAGES_MAX)
            pages = crawl if task.get("depth") is None else min(pages, crawl)
        if _OPERATOR.search(str(task.get("keyword") or "")):
            pages *= _OPERATOR_TIMES
        extras = sum(task.get(name) not in (None, False, "false", 0) for name in _SERP_EXTRAS)
        held += (pages + extras) * _priority_times(task)
    return held


def _restores(task: dict) -> bool:
    """Whether the vendor restores poisoned results, on unless the task opts out or asks for Web mode."""
    if _WEB_MODE.search(f"{task.get('url') or ''} {task.get('search_param') or ''}"):
        return False
    return task.get("resolve_poisoned_results", True) not in (False, "false")


def organic_held(request: Request) -> dict[str, int]:
    """`serp_held` for Google organic, with the page that restores poisoned results as the base."""
    tasks = _tasks(request) or [{}]
    plain = [{k: v for k, v in task.items() if k != "resolve_poisoned_results"} for task in tasks]
    return {"units": serp_held(replace(request, body=plain)), "base": sum(_restores(task) * _priority_times(task) for task in tasks)}


def _flag(task: dict, name: str) -> bool:
    return task.get(name) not in (None, False, "false", 0)


def _batch(units: Callable[[dict], int]) -> Callable[[Request], int]:
    """A hold over every task sent, each twice over at `priority` 2."""
    def held(request: Request) -> int:
        return sum(units(task) * _priority_times(task) for task in _tasks(request) or [{}])
    return held


def _pages(size: int, top: int, *, operators: bool = False) -> Callable[[dict], int]:
    """A task's pages of `size` results: its `depth`, at most `max_crawl_pages`, multiplied by each
    paid option it sets."""
    def pages(task: dict) -> int:
        held = _blocks(task, size, size, top)
        if (crawl := task.get("max_crawl_pages")) is not None:
            crawl = _whole(crawl, 1, _CRAWL_PAGES_MAX)
            held = crawl if task.get("depth") is None else min(held, crawl)
        if operators and _OPERATOR.search(str(task.get("keyword") or "")):
            held *= _OPERATOR_TIMES
        for option, times in (("calculate_rectangles", 2), ("get_website_url", 10), ("get_shops_on_google", 2)):
            held *= times if _flag(task, option) else 1
        return held
    return pages


def _with_language(task: dict) -> int:
    return _blocks(task, 10, 10, 4490) + (_flag(task, "language_code") or _flag(task, "language_name"))


tasks_held = _batch(lambda task: 1)
pages_of_10_held = _batch(_pages(10, 700))
pages_of_20_held = _batch(_pages(20, 700))
pages_of_25_held = _batch(_pages(25, 500))
pages_of_30_held = _batch(_pages(30, 210))
pages_of_100_held = _batch(_pages(100, 700, operators=True))
pages_of_150_held = _batch(_pages(150, 100_000))
ads_held = _batch(_pages(40, 700))
tripadvisor_reviews_held = _batch(_with_language)


def updates_held(request: Request) -> dict[str, int]:
    """Blocks of 10 business updates, with one task fee per task as the base."""
    return {"units": _batch(_pages(10, 4490))(request), "base": tasks_held(request)}


def extended_reviews_held(request: Request) -> dict[str, int]:
    """Blocks of 20 reviews; the base is the surcharge for how the business is named, two for a
    keyword and one for an id. A search operator in the keyword multiplies the whole charge."""
    def operator_times(task: dict) -> int:
        return _OPERATOR_TIMES if _OPERATOR.search(str(task.get("keyword") or "")) else 1

    def fees(task: dict) -> int:
        by_id = task.get("keyword") is None and (_flag(task, "place_id") or _flag(task, "cid"))
        return (1 if by_id else 2) * operator_times(task)

    return {"units": _batch(_pages(20, 1000, operators=True))(request), "base": _batch(fees)(request)}


def google_reviews_held(request: Request) -> int:
    """Reviews held for Google reviews billed per block of 10, over every task sent, twice over at
    `priority` 2."""
    return sum(_blocks(task, 10, 10, 4490) * 10 * _priority_times(task) for task in _tasks(request) or [{}])


def reviews_held(request: Request) -> int:
    """`google_reviews_held` for the reviews billed per block of 20."""
    return sum(_blocks(task, 20, 20, 200) * 20 * _priority_times(task) for task in _tasks(request) or [{}])
