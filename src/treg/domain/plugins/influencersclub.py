"""influencers.club: the outcome rule its enrichment rows name, and the count its searches bill."""

from __future__ import annotations

from . import Answer, Request, rows_billed

_PLATFORMS = ("instagram", "youtube", "tiktok", "twitter", "twitch", "onlyfans", "snapchat", "discord",
              "pinterest", "facebook", "linkedin")


def no_creator(request: Request | None, answer: Answer) -> bool:
    """The answer carries no profile on any platform."""
    result = answer.body.get("result") if isinstance(answer.body, dict) else None
    return not isinstance(result, dict) or not any(result.get(name) for name in _PLATFORMS)


def creators_returned(request: Request, answer: Answer) -> int:
    """The creators listed; an `accounts` that is not a list names none."""
    rows = answer.body.get("accounts") if isinstance(answer.body, dict) else None
    paging = request.body.get("paging") if isinstance(request.body, dict) else None
    return rows_billed(rows, paging.get("limit") if isinstance(paging, dict) else None) or 0
