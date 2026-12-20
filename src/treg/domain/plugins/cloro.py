"""Cloro's request-dependent Bing Search price."""

import math

from . import Request


def bing_search_units(request: Request) -> float:
    """Cloro's credits in units of its three-credit base search, two credits per add-on. A third
    of a unit has no exact decimal, so it is cut to nine places: priced in whole micro-dollars,
    rounding up, the units cost exactly the credits and never more."""
    body = request.body if isinstance(request.body, dict) else {}
    try:
        pages = int(str(body.get("pages", 1)))
    except ValueError:
        pages = 10
    if not 1 <= pages <= 10:
        pages = 10
    include = body.get("include")
    overview = include.get("aioverview") if isinstance(include, dict) else None
    extra_pages = pages - 1
    has_overview = overview is True or isinstance(overview, dict)
    credits = 3 + 2 * extra_pages + 2 * has_overview
    return math.floor(credits / 3 * 10**9) / 10**9
