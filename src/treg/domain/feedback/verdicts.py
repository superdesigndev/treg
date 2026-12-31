"""What agents said about a catalog endpoint after using its result: the aggregate the catalog shows.

One team is one vote per endpoint. A team's several reviews of one endpoint split its vote across
the verdicts it gave, so an agent that rates every call of a batch weighs as much as a team that
rated once; that is what lets volunteered reviews count alongside invited ones. `not_sure` is not
a verdict and is left out. An endpoint below `MIN_TEAMS` teams publishes nothing: a share of
three teams is an anecdote. The reasons agents give are never published.

The score is only comparable between sibling endpoints of one capability (models lean toward
`useful`, and a harder job draws harsher verdicts), which is why it is shown per endpoint and
never rolled up per provider.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import CallReview

VERDICTS = ("useful", "partly", "not_useful")
WINDOW_DAYS = 90
MIN_TEAMS = 5
MIN_REASON_CHARS = 40
# How many teams rated an endpoint is published as the band it falls in (its floor), never exactly:
# an exact count next to the shares would give each small group's votes away, and a count that
# moves from 5 to 6 would say how the new team voted.
TEAM_BANDS = (5, 10, 25, 50)


@dataclass(frozen=True)
class Review:
    endpoint_id: str
    org_id: int
    usefulness: str


async def since(db: AsyncSession, start: datetime) -> list[Review]:
    rows = await db.execute(select(
        CallReview.endpoint_id, CallReview.org_id, CallReview.usefulness,
    ).where(CallReview.created_at >= start, CallReview.usefulness.in_(VERDICTS)))
    return [Review(*row) for row in rows]


def team_band(n: int) -> int:
    return max((b for b in TEAM_BANDS if b <= n), default=0)


# Contact data an agent copied from its result into a reason. The review tool asks agents to leave
# private data out; a reason that still carries an email address, a phone number or a personal
# profile link is not sent to the privacy judge either.
_EMAIL = re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)+")
# Separators include every Unicode dash (non-breaking hyphen, en dash, minus sign, ...), slashes and
# colons, so a date-time stays one run for `_DATETIME` to judge whole.
_PHONE = re.compile(r"\+?\d[\d\s().:/\-\u2010-\u2015\u2212\uFE58\uFE63\uFF0D]{6,}\d")
_PHONE_DIGITS = 9
# A run of digits that is wholly real dates and clock times (`2026-11-22 14:00`,
# `01.11.2026 – 22.11.2026`) is not a phone number. A run with any digit left over is judged whole,
# so a number grouped like a date (`2012.03.04.56`) is still a phone.
_MONTH, _DAY = r"(?:0?[1-9]|1[0-2])", r"(?:0?[1-9]|[12]\d|3[01])"
_DATETIME = re.compile(
    rf"(?<!\d)(?:(?:19|20)\d\d([-/.]){_MONTH}\1{_DAY}"
    rf"|{_DAY}([-/.]){_MONTH}\2(?:19|20)\d\d|{_MONTH}([-/.]){_DAY}\3(?:19|20)\d\d"
    r"|(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?)(?!\d)")
# A person's LinkedIn page: public profile, old public profile, Sales Navigator lead or Recruiter.
_PROFILE = re.compile(r"linkedin\.com/(?:in|pub|sales/lead|sales/people|talent/profile)/", re.IGNORECASE)
def carries_contact_data(reason: str) -> bool:
    return bool(_EMAIL.search(reason) or _PROFILE.search(reason) or any(
        _is_phone(m.group()) for m in _PHONE.finditer(reason)))


def _is_phone(run: str) -> bool:
    if not any(c.isdigit() for c in _DATETIME.sub("", run)):
        return False
    return sum(c.isdigit() for c in run) >= _PHONE_DIGITS


def quotable(reason: str | None) -> bool:
    """A reason long enough to say something about the endpoint, and carrying no contact data: the
    ones `application.review_judge` asks the privacy question about."""
    text = (reason or "").strip()
    return len(text) >= MIN_REASON_CHARS and not carries_contact_data(text)


def summarize(reviews: list[Review], *, min_teams: int = MIN_TEAMS) -> dict[str, dict]:
    """Per endpoint id with at least `min_teams` teams: `{teams, share}`, `teams` banded."""
    by_endpoint: dict[str, dict[int, list[str]]] = {}
    for r in reviews:
        by_endpoint.setdefault(r.endpoint_id, {}).setdefault(r.org_id, []).append(r.usefulness)
    out: dict[str, dict] = {}
    for endpoint_id, teams in by_endpoint.items():
        if len(teams) < min_teams:
            continue
        votes = dict.fromkeys(VERDICTS, 0.0)
        for given in teams.values():
            for verdict in given:
                votes[verdict] += 1 / len(given)
        # Two places: enough to read, not enough to reconstruct one team's votes.
        out[endpoint_id] = {"teams": team_band(len(teams)),
                            "share": {v: round(votes[v] / len(teams), 2) for v in VERDICTS}}
    return out
