"""What an example answer never keeps: the state of the account that recorded it.

A provider's answer can report the caller's own allowance, balance, plan or account id next to the
data. Those say nothing about what the endpoint returns, so every script that saves an example
passes the answer through `scrub` first, and `tests/test_catalog_examples_scrubbed.py` fails when a
committed example differs from its scrubbed form.

`RULES` removes a member. `PLACEHOLDERS` keeps the member and its type but not its value, for an
endpoint whose answer is the account, where removing the member would remove the shape. Every
value an example masks is named in one of the two, never edited by hand, so saving the example
again keeps it masked. Both are
keyed by a provider (an endpoint id's first segment) or by one endpoint id. A path is dotted: `[]`
walks every item of a list and `*` every member of an object.
"""

from __future__ import annotations

import copy
import re

RULES: dict[str, tuple[str, ...]] = {
    "apify": ("data.userId",),
    "blitzapi": ("fair_usage.records_remaining", "fair_usage.rate_limit.remaining_this_second"),
    "bounceban": ("credits_remaining",),
    "branddev": ("key_metadata.credits_remaining",),
    "crawl4ai": ("data.usage.remaining_before", "data.usage.lines.[].proxy",
                 "[].result.usage.remaining_before", "[].result.usage.lines.[].proxy"),
    "computesdk": ("sandbox.actor", "sandboxes.[].actor", "quote.creditBalanceUsd", "quote.topUpPath",
                   "plan.creditBalanceUsd", "plan.topUpPath"),
    "dropcontact": ("credits_left",),
    "fiber-ai": ("chargeInfo.lowCreditAlert",),
    "filtrat-finder": ("credits_remaining",),
    "influencersclub": ("credits_left", "trial_searches_left"),
    "jobspipe": ("balance", "metadata.credits_remaining", "metadata.credits_allowance"),
    "quickenrich": ("meta.remaining_credits",),
    "queryingai": (
        "task.priority", "task.createdAt", "task.latencyMs", "requestId", "results.[].id", "statuses.[].id",
        "response.conversation", "response.citationPills.[].citationPillId",
        "response.aioverview.citationPills.[].citationPillId", "response.sources.[].thumbnail",
        "response.serp", "response.results.[].text", "response.results.[].snippet",
        "response.organicResults.[].redirectLink", "response.relatedSearches.[].link", "response.videos.[].link",
        "response.newsResults.[].link", "response.newsResults.[].snippet", "response.newsResults.[].thumbnail",
        "response.newsResults.[].redirectLink", "response.places.[].mapsUrl", "response.places.[].placeId",
        "response.places.[].phoneNumber", "response.places.[].location",
    ),
    "queryingai.ai-search.chatgpt.scrape": ("response.sources.[].url",),
    "scrapecreators": ("credits_remaining",),
    "scrubby": ("remaining_credits",),
    "sumble": ("credits_remaining",),
    "unlimitedscrapers": ("request_id",),
    "thecompaniesapi": ("meta.credits",),
    "trykitt": ("credits.remainingCredits",),
}

# A value of AUTO is replaced by type: a number by 100, a date by the first day of 2026, any other
# string by "REDACTED", an object or a list member by member; a boolean and a null stay.
AUTO = object()


def _auto(*paths: str) -> dict[str, object]:
    return dict.fromkeys(paths, AUTO)


VIRLO_AUTHOR = ("author.handle", "author.display_name", "author.avatar_url", "author.id")
US_AUTHOR = ("user_id", "username", "nickname", "sec_uid", "avatar")
US_ACCOUNT = (*US_AUTHOR, "bio", "url")

PLACEHOLDERS: dict[str, dict[str, object]] = {
    "leadsforge": {"clientRequestID": "my-request-123", "jobs.[].clientRequestID": "my-request-123"},
    "lusha": {"billing.lowBalance": False},
    "anymailfinder.account": {**_auto("credits_left"), "email": "person@example.com"},
    "agentline.account.balance": _auto("account_id", "balance", "account_since", "affordable", "rates", "uk.rates",
                                       "uk.numbers", "uk.renewals_next_30_days"),
    "apify.account.usage": {
        **_auto("data.id", "data.username", "data.email", "data.createdAt", "data.proxy", "data.plan"),
        "data.isPaying": False, "data.profile.name": "Account Owner", "data.plan.id": "PLAN", "data.plan.tier": "TIER",
        "data.plan.description": "PLAN", "data.plan.supportLevel": "TIER",
        "data.plan.availableProxyGroups": {}, "data.plan.enabledPlatformFeatures": ["FEATURE"],
        "data.plan.availableAddOns": ["ADD_ON"], "data.proxy.groups.[].name": "GROUP",
        "data.effectivePlatformFeatures.*.isEnabled": False,
    },
    "atly.account.usage": {**_auto("key_id", "label", "call_id", "quota.limit", "quota.remaining",
                                   "quota.resets_at"), "tier": "TIER"},
    "bounceban.account.usage": {**_auto("available_credits"), "owner_email": "owner@example.com", "rate_limit.[].limit": "100 per second"},
    "cloro.account.usage": _auto("remaining", "perCycle", "cycleResetsAt"),
    "companyenrich.account.me": {**_auto("credits", "capabilities"),
                                 "userId": "00000000-0000-0000-0000-000000000000"},
    "computesdk.sandboxes.costs": _auto("running", "settled", "totalUsd", "byProvider"),
    "crawl4ai.account.usage": {
        **_auto("credit_mc", "free_mc", "spend_cap_mc", "spend_month_mc", "topups"),
        "credit": "100.00", "free": "100.00", "spend_month": "100.00", "free_period": "2026-01",
        "has_card": False, "tier": "TIER", "billing_email": "",
    },
    "dataforseo.account.usage": _auto(
        "tasks.[].result.[].login", "tasks.[].result.[].timezone", "tasks.[].result.[].money.total",
        "tasks.[].result.[].money.balance", "tasks.[].result.[].backlinks_subscription_expiry_date",
        "tasks.[].result.[].llm_mentions_subscription_expiry_date"),
    "diffbot.account": {**_auto("planCredits", "planStart", "created", "usage.[].*"), "plan": "PLAN",
                        "name": "REDACTED", "token": "REDACTED", "email": "person@example.com"},
    "findymail.credits": {**_auto("credits", "verifier_credits", "pricing", "id"), "email": "jane@example.com"},
    "hunter.account.usage": {**_auto("data.plan_level", "data.reset_date", "data.team_id", "data.requests",
                                     "data.calls.used", "data.calls.available"), "data.plan_name": "PLAN",
                             **dict.fromkeys(("data.first_name", "data.last_name", "data.email"), "[redacted]")},
    "influencersclub.account.usage": _auto("credits_available", "credits_used"),
    "leadmagic.account.usage": _auto("credits", "credits_frozen", "credits_liquid"),
    "leadsforge.account.usage": _auto("availableCredits", "reservedCredits"),
    "leewou.account.usage": {**_auto("balance", "reserved", "grants.[].credits", "grants.[].remaining",
                                     "grants.[].expires_at", "period_start", "period_end", "requests",
                                     "billable_requests"), "grants.[].source": "PLAN"},
    "lusha.account.usage": {**_auto("credits", "rateLimits", "plan"), "plan.category": "PLAN"},
    "mapsdata.account.jobs.list": _auto("data.[].id", "next_cursor"),
    "mapsdata.account.usage": {**_auto("leads_used", "max_leads_per_scrape"), "plan_tier": "TIER"},
    "meta-ads.accounts": {**_auto("data.[].account_id", "paging"), "data.[].id": "act_REDACTED"},
    "millionverifier.account.usage": _auto("credits", "bulk_credits", "renewing_credits", "plan"),
    "mobiusengine-jobs.account.balance": _auto("balance_usd", "balance_micro"),
    "moz.account.usage": _auto("rows_consumed"),
    "oceanio.account.balance": _auto("credits", "dailyLimitRateLeft", "dailyLimitRateSecondsToReset"),
    "orbisearch.account.usage": {**_auto("credits"), "user_id": "user_example"},
    "predictleads.account.subscription": _auto(
        "data.[].id", "data.[].attributes.monthly_credits_quota", "data.[].attributes.monthly_credits_used"),
    "queryingai": {"task.id": "8f2c1e40-0000-0000-0000-000000000000"},
    "queryingai.account.usage": _auto("*"),
    "scrapecreators.account.usage": {**_auto("creditCount"), "message": "You have 100 credits remaining."},
    "scrapecreators.v1-account-get-api-usage": {
        **_auto("[].id", "[].endpoint", "[].duration_ms", "[].duration_secs", "[].response_time",
                "[].request_time", "[].created_at", "[].request_payload", "[].user_agent"),
        **dict.fromkeys(("[].api_token", "[].ip_address", "[].user_id", "[].team_id", "[].log_id",
                         "[].response_key"), "[redacted]"),
        "[].api_key": "REDACTED",
    },
    "scrapecreators.v1-account-get-daily-usage-count": _auto("[].*"),
    "scrapecreators.v1-account-get-most-used-routes": _auto("[].*"),
    "seranking.account.usage": {
        **_auto("subscription_info.units_limit", "subscription_info.units_left"),
        "subscription_info.start_date": "[redacted]", "subscription_info.expiraton_date": "[redacted]",
    },
    "serpapi.account.usage": {
        **_auto("account_id", "account_email", "plan_monthly_price", "plan_renewal_date",
                "searches_per_month", "plan_searches_left", "extra_credits", "total_searches_left",
                "this_month_usage", "this_hour_searches", "last_hour_searches", "account_rate_limit_per_hour"),
        "plan_id": "PLAN", "plan_name": "PLAN", "api_key": "REDACTED",
    },
    "sixtyfour.account.balance": _auto("credits"),
    "tastelabs": _auto("session_id"),
    "tastelabs.account.usage": _auto("account", "credits.balance", "last_30_days"),
    "tastelabs.companies.brand.styleguide.status": {"artifacts.*.url": "https://example.com/signed-link"},
    "tastelabs.web.design.search": {"results.[].screenshot_url": "https://example.com/signed-link",
                                    "results.[].full_page_screenshot_url": "https://example.com/signed-link"},
    "theirstack.account.balance": _auto("api_credits", "used_api_credits", "ui_credits", "used_ui_credits"),
    "tomba.account.logs": _auto("data.[].id", "data.[].user_id", "data.[].uri", "data.[].params",
                                "data.[].type", "data.[].route_name", "data.[].country",
                                "data.[].user_agent", "data.[].created_at")
                          | {"data.[].hash": "<scrubbed>", "data.[].ip_address": "203.0.113.10"},
    "tomba.account.rate_limits": _auto("data.*.limits", "data.*.usage"),
    "tomba.account.usage": _auto("data.[].*", "total"),
    # Virlo: the people in a list who are not the call's own target (commenters, the authors of
    # search, hashtag and sound results, creators a search found, sound owners).
    **{f"virloai.{ep}": _auto(*(f"data.[].{f}" for f in VIRLO_AUTHOR), "data.[].url", "data.[].caption") for ep in (
        "tiktok.search.videos", "instagram.search.reels", "youtube.search.shorts",
        "tiktok.hashtag.videos", "instagram.hashtag.posts", "youtube.hashtag.videos",
        "tiktok.video.comments", "instagram.post.comments", "youtube.video.comments",
    )},
    "virloai.shortform.search.videos": _auto(
        "data.videos.[].author.username", "data.videos.[].author.avatar_url", "data.videos.[].author.id",
        "data.videos.[].url", "data.videos.[].description",
        "data.videos.[].sound.owner_handle", "data.videos.[].sound.owner_nickname",
        "data.overview.top_creators.[].username", "data.overview.top_creators.[].avatar_url"),
    "virloai.creators.search": _auto(
        "data.creators.[].author_id", "data.creators.[].username", "data.creators.[].display_name",
        "data.creators.[].bio", "data.creators.[].avatar_url", "data.creators.[].profile_url",
        "data.creators.[].recent_videos"),
    "virloai.shortform.sound.videos": _auto("data.[].author.username", "data.[].author.avatar_url",
                                            "data.[].author.id", "data.[].url", "data.[].description"),
    "virloai.shortform.format.detail": _auto("data.examples.[].author.username", "data.examples.[].author.avatar_url",
                                              "data.examples.[].url"),
    "virloai.shortform.trends.formats": _auto("data.[].examples.[].author.username", "data.[].examples.[].author.avatar_url",
                                              "data.[].examples.[].url"),
    "virloai.shortform.trends.hooks": _auto("data.[].video.author_handle", "data.[].video.url"),
    "virloai.shortform.search.hooks": _auto("data.[].video.author_handle", "data.[].video.url"),
    "virloai.shortform.videos.top": _auto("data.[].author_id", "data.[].url", "data.[].description"),
    **{f"virloai.{ep}": _auto("data.[].owner_handle", "data.[].owner_nickname") for ep in (
        "shortform.trends.sounds", "shortform.trends.sounds.breakout", "shortform.search.sounds",
        "shortform.creator.sounds",
    )},
    "virloai.shortform.sound.detail": _auto("data.owner_handle", "data.owner_nickname"),
    # Unlimited Scrapers: the people in a list who are not the call's own target (followers, followed
    # accounts, accounts a search found, commenters, the authors of search, hashtag and sound results).
    **{f"unlimitedscrapers.{ep}": _auto(*(f"data.[].{f}" for f in US_ACCOUNT)) for ep in (
        "tiktok.user.followers", "tiktok.user.following", "tiktok.search.users",
    )},
    **{f"unlimitedscrapers.{ep}": _auto(*(f"data.[].author.{f}" for f in US_AUTHOR), "data.[].text") for ep in (
        "tiktok.video.comments", "tiktok.comment.replies",
    )},
    **{f"unlimitedscrapers.{ep}": _auto(*(f"data.[].author.{f}" for f in US_AUTHOR), "data.[].desc", "data.[].url",
                                        "data.[].id", "data.[].cover", "data.[].music.author",
                                        "data.[].music.title", "data.[].music.id") for ep in (
        "tiktok.search.videos", "tiktok.hashtag.videos", "tiktok.music.videos",
    )},
}

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(T[\d:.]+(Z|[+-]\d{2}:?\d{2})?)?")
_TRUNCATED = re.compile(r"^… .* truncated")


def _placeholder(value):
    if isinstance(value, dict):
        return {k: _placeholder(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_placeholder(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return 100
    if isinstance(value, float):
        return 100.0
    if _TRUNCATED.match(value):
        return value
    if match := _DATE.match(value):
        return "2026-01-01T00:00:00Z" if match.group(1) else "2026-01-01"
    return "100" if value.replace(".", "", 1).isdigit() else "REDACTED"


def _visit(node, parts: list[str], act) -> None:
    """Call `act(container, key)` for every member `parts` names under `node`."""
    head, rest = parts[0], parts[1:]
    if head == "[]":
        if isinstance(node, list) and rest:
            for item in node:
                _visit(item, rest, act)
        return
    if not isinstance(node, dict):
        return
    for key in (list(node) if head == "*" else [head] if head in node else []):
        if rest:
            _visit(node[key], rest, act)
        else:
            act(node, key)


def endpoint_id(filename: str) -> str:
    """The endpoint an example file belongs to."""
    return filename.removesuffix(".json").removesuffix(".terminal")


def scrub(endpoint: str, doc):
    """`doc` without the account state of `endpoint`; `doc` itself is not changed."""
    keys = (endpoint.split(".")[0], endpoint)
    if not any(key in table for key in keys for table in (RULES, PLACEHOLDERS)):
        return doc
    out = copy.deepcopy(doc)
    for key in dict.fromkeys(keys):
        for path in RULES.get(key, ()):
            _visit(out, path.split("."), lambda node, member: node.pop(member))
        # Longer paths last, so a named member overrides the placeholder of the object holding it.
        for path, value in sorted(PLACEHOLDERS.get(key, {}).items(), key=lambda kv: (kv[1] is not AUTO, len(kv[0]))):
            def put(node, member, value=value):
                node[member] = _placeholder(node[member]) if value is AUTO else copy.deepcopy(value)
            _visit(out, path.split("."), put)
    return out
