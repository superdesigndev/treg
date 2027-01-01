"""Querying.ai can publish captures or bill a separate analysis task outside the answer."""

from ...page_text import pages_miss
from . import Answer, Request, at


def answer_options(request: Request) -> dict | None:
    body = request.body
    if not isinstance(body, dict):
        return {"message": "Send a JSON object."}
    include = body.get("include", {})
    flags = {"markdown", "searchQueries", "ads", "shopping", "analysis", "resolvedPlaces", "inlineImages"}
    if (not isinstance(include, dict) or include.keys() - flags
            or any(type(value) is not bool for value in include.values())):
        return {"parameter": "body.include", "message": "Use your own key for other output options.",
                "expected": "Boolean flags: " + ", ".join(sorted(flags))}
    if "state" in body and "location" in body:
        return {"parameter": "body.location", "message": "Choose either state or location."}
    if "followUps" in body:
        turns = body["followUps"]
        if not isinstance(turns, list) or not 1 <= len(turns) <= 4 or any(
            not isinstance(turn, dict) or set(turn) not in ({"prompt"}, {"select"}) for turn in turns
        ):
            return {"parameter": "body.followUps", "message": "Send one to four prompt or select objects."}
    return None


def extract_used(request: Request, answer: Answer) -> int:
    """The provider keeps running and bills timed-out pages omitted from results."""
    statuses = at(answer.body, "statuses")
    results = at(answer.body, "results")
    count = len(results) if isinstance(results, list) else 0
    if isinstance(statuses, list):
        count += sum(at(item, "error", "tag") == "CRAWL_LIVECRAWL_TIMEOUT" for item in statuses)
    return count


def no_page(request: Request | None, answer: Answer) -> bool:
    return pages_miss(at(answer.body, "results"), "markdown", "text", "highlights")
