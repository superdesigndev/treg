"""Fields an example answer never keeps: the ones that describe the account that recorded it.

A provider's answer can report the caller's own allowance, balance or account id next to the data.
Those say nothing about what the endpoint returns, so every script that saves an example passes the
answer through `scrub` first, and `tests/test_catalog_examples_scrubbed.py` fails when a committed
example still holds one.

A rule is the provider (an endpoint id's first segment) and a dotted path; `[]` walks every item
of a list. An account endpoint, whose whole answer is the account, is not covered here.
"""

from __future__ import annotations

import copy

RULES: dict[str, tuple[str, ...]] = {
    "apify": ("data.userId",),
    "blitzapi": ("fair_usage.records_remaining", "fair_usage.rate_limit.remaining_this_second"),
    "bounceban": ("credits_remaining",),
    "branddev": ("key_metadata.credits_remaining",),
    "crawl4ai": ("data.usage.remaining_before", "data.usage.lines.[].proxy",
                 "[].result.usage.remaining_before", "[].result.usage.lines.[].proxy"),
    "dropcontact": ("credits_left",),
    "fiber-ai": ("chargeInfo.lowCreditAlert",),
    "filtrat-finder": ("credits_remaining",),
    "influencersclub": ("credits_left", "trial_searches_left"),
    "jobspipe": ("balance", "metadata.credits_remaining", "metadata.credits_allowance"),
    "quickenrich": ("meta.remaining_credits",),
    "scrapecreators": ("credits_remaining",),
    "scrubby": ("remaining_credits",),
    "sumble": ("credits_remaining",),
    "thecompaniesapi": ("meta.credits",),
    "trykitt": ("credits.remainingCredits",),
}


def _drop(node, parts: list[str]) -> int:
    head, rest = parts[0], parts[1:]
    if head == "[]":
        return sum(_drop(item, rest) for item in node) if isinstance(node, list) and rest else 0
    if not isinstance(node, dict) or head not in node:
        return 0
    if rest:
        return _drop(node[head], rest)
    del node[head]
    return 1


def scrub(endpoint_id: str, doc):
    """`doc` without the account fields of `endpoint_id`'s provider; `doc` itself is not changed."""
    rules = RULES.get(endpoint_id.split(".")[0])
    if not rules:
        return doc
    out = copy.deepcopy(doc)
    for path in rules:
        _drop(out, path.split("."))
    return out
