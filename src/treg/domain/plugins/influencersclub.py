"""influencers.club: the outcome rule its enrichment rows name."""

from __future__ import annotations

from . import Answer, Request

_PLATFORMS = ("instagram", "youtube", "tiktok", "twitter", "twitch", "onlyfans", "snapchat", "discord",
              "pinterest", "facebook", "linkedin")


def no_creator(request: Request | None, answer: Answer) -> bool:
    """The answer carries no profile on any platform."""
    result = answer.body.get("result") if isinstance(answer.body, dict) else None
    return not isinstance(result, dict) or not any(result.get(name) for name in _PLATFORMS)
