"""Cloro's request-dependent prices: the `state` add-on of its answer scrapes, Bing AI Mode's
ads, and Bing Search."""

import math

from . import Request, at, blank


def _units(credits: int, base: int) -> float:
    """Credits in units of a row's base price. A third of a unit has no exact decimal, so it is cut
    to nine places: priced in whole micro-dollars, rounding up, the units cost exactly the credits
    and never more."""
    return math.floor(credits / base * 10**9) / 10**9


def bing_search_units(request: Request) -> float:
    """Cloro's credits in units of its three-credit base search, two credits per add-on."""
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
    return _units(3 + 2 * extra_pages + 2 * has_overview, 3)


def _scrape_units(request: Request, base: int) -> float:
    """An answer scrape at its base credits; naming a US `state` adds two."""
    return _units(base if blank(at(request.body, "state")) else base + 2, base)


def four_credit_scrape_units(request: Request) -> float:
    return _scrape_units(request, 4)


def bing_ai_mode_units(request: Request) -> float:
    """A four-credit scrape where asking for ads adds one credit, whether or not Bing shows any."""
    state = not blank(at(request.body, "state"))
    ads = bool(at(request.body, "include", "ads"))
    return _units(4 + 2 * state + ads, 4)


def five_credit_scrape_units(request: Request) -> float:
    return _scrape_units(request, 5)


def seven_credit_scrape_units(request: Request) -> float:
    return _scrape_units(request, 7)
