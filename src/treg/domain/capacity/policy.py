"""Capacity policies: what each treg-owned account meters, how it is funded, and the pure rule
that turns the latest snapshot into a served/exhausted state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from ...models import CapacityPolicy, CapacitySnapshot
from ...timeutil import utcnow_naive
from .collectors import NO_BALANCE_API, all_platform_providers, extra_accounts, split_account

AGGREGATORS = ("orthogonal", "monid")
"""The overflow aggregators — prepaid accounts of ours that run dry like any vendor's."""

# What we KNOW about each account: capacity_type / funding_mode / source. Anything not listed
# imports as unknown/unknown and is flagged by the sweep - a policy row must be classified by a
# person, never guessed by code.
_KNOWN: dict[str, tuple[str, str, str]] = {
    "everyinfra": ("cash", "unknown", "api"),
    "orbisearch": ("credits", "manual", "api"),
    "vaquill": ("credits", "unknown", "api"),
    "queryingai": ("credits", "unknown", "api"),
    "bloomberry": ("monthly_quota", "quota_reset", "api"),
    "theirstack": ("credits", "manual", "api"),
    "jobspipe": ("monthly_quota", "quota_reset", "api"),
    "forager": ("monthly_quota", "quota_reset", "api"),
    "millionphones": ("credits", "subscription", "api"),
    "descovo": ("monthly_quota", "quota_reset", "api"),
    "getxapi": ("credits", "manual", "api"),
    "datalegion": ("credits", "manual", "manual"),
    "virloai": ("credits", "manual", "api"),
    "unlimitedscrapers": ("cash", "manual", "api"),
    "tastelabs": ("credits", "subscription", "api"),
    "upcell": ("credits", "manual", "api"),
    "surfe": ("credits", "manual", "api"),
    "hirebase": ("monthly_quota", "quota_reset", "api"),
    "enrichlayer": ("credits", "auto_recharge", "api"),
    "adyntel": ("credits", "manual", "manual"),
    "dropleads": ("credits", "manual", "api"),
    "trykitt": ("cash", "manual", "api"),
    "harvestapi": ("cash", "auto_recharge", "api"),  # Owner will enable vendor auto top-up for production.
    "fetchinio": ("credits", "manual", "api"),
    "sixtyfour": ("credits", "subscription", "api"),
    "leadocean": ("rolling_quota", "quota_reset", "api"),
    "blitzapi": ("monthly_quota", "quota_reset", "api"),
    "dataforseo": ("cash", "auto_recharge", "api"),
    "tikhub": ("cash", "auto_recharge", "api"),
    "tinyfish": ("cash", "manual", "api"),
    "lusha": ("credits", "auto_recharge", "api"),
    "scrapecreators": ("credits", "manual", "api"),
    "contactout": ("credits", "unknown", "api"),  # independent pools; overages unconfirmed
    "leadmagic": ("credits", "manual", "api"),
    "findymail": ("credits", "manual", "api"),
    "anymailfinder": ("credits", "manual", "api"),
    "enrow": ("credits", "manual", "api"),
    "filtrat": ("credits", "manual", "api"),
    "filtrat_finder": ("credits", "manual", "api"),
    "leadsforge": ("credits", "manual", "api"),
    "thecompaniesapi": ("credits", "manual", "api"),
    "tomba": ("monthly_quota", "quota_reset", "api"),
    "hunter": ("monthly_quota", "quota_reset", "api"),
    "quickenrich": ("monthly_quota", "quota_reset", "none"),
    "prospeo": ("monthly_quota", "quota_reset", "api"),
    "aiark": ("monthly_quota", "quota_reset", "api"),
    "wiza": ("credits", "manual", "api"),
    "limadata": ("credits", "auto_recharge", "manual"),
    # Manually verified in the Developer Portal: vendor auto-recharge is enabled. treg neither
    # reads nor changes that setting, so the observation source remains manual.
    "trestleiq": ("cash", "auto_recharge", "manual"),
    # Prepaid bundles bought by hand; the free balance route returns the exact credit count.
    "hlrlookup": ("credits", "manual", "api"),
    "tavily": ("credits", "manual", "api"),
    "search1api": ("credits", "auto_recharge", "api"),
    "bravesearch": ("cash", "auto_recharge", "manual"),
    "octen": ("cash", "manual", "manual"),
    "typesafe": ("cash", "manual", "manual"),
    "linkup": ("cash", "manual", "api"),
    # The balance route needs an Account API OAuth token, not the API key treg holds.
    "parallel": ("cash", "manual", "manual"),
    "you": ("cash", "auto_recharge", "api"),
    "valyu": ("credits", "subscription", "manual"),
    # The API supplies the exact credit balance; vendor auto recharge was manually enabled and
    # verified in the Serper dashboard.
    "serper": ("credits", "auto_recharge", "api"),
    "litescrape": ("requests", "manual", "api"),
    "keenable": ("requests", "manual", "manual"),
    "olostep": ("credits", "manual", "api"),
    "firecrawl": ("credits", "subscription", "api"),
    "spidercloud": ("cash", "auto_recharge", "api"),
    "perplexity": ("cash", "auto_recharge", "manual"),
    # The shared account uses subscription funding; the API supplies its exact credit balance.
    "scrapegraphai": ("credits", "subscription", "api"),
    "getleadsio": ("credits", "manual", "api"),
    "sumble": ("monthly_quota", "quota_reset", "api"),
    "moltsets": ("rolling_quota", "subscription", "api"),
    "openmart": ("credits", "subscription", "api"),
    "scrubby": ("credits", "manual", "manual"),
    "predictleads": ("monthly_quota", "quota_reset", "api"),
    "companyenrich": ("credits", "manual", "api"),
    "apollo": ("credits", "manual", "api"),
    "oceanio": ("credits", "manual", "api"),
    "icypeas": ("credits", "manual", "api"),
    "fiber_ai": ("credits", "manual", "api"),
    "branddev": ("credits", "manual", "api"),
    "influencersclub": ("credits", "manual", "api"),
    # Postpaid under a credit limit; the card on file is charged each month, which frees the limit.
    "leewou": ("credits", "auto_recharge", "api"),
    "pdl": ("credits", "manual", "headers"),
    "serpapi": ("monthly_quota", "quota_reset", "api"),
    "serpstat": ("monthly_quota", "quota_reset", "api"),
    "spyfu": ("monthly_quota", "quota_reset", "api"),
    "coingecko": ("monthly_quota", "quota_reset", "api"),
    "seranking": ("credits", "manual", "api"),
    "moz": ("monthly_quota", "quota_reset", "api"),
    "diffbot": ("monthly_quota", "quota_reset", "api"),
    "apify": ("cash", "manual", "api"),
    "twelvedata": ("requests", "subscription", "api"),
    "financialdatasets": ("credits", "auto_recharge", "manual"),
    "fishaudio": ("cash", "manual", "api"),
    "agentline": ("cash", "manual", "api"),
    "computesdk": ("cash", "manual", "api"),
    "bounceban": ("credits", "manual", "api"),
    # The free API reports only the current balance, not whether vendor Auto-Pay is enabled.
    # Treat replenishment as manual until that account setting is explicitly verified.
    "zerobounce": ("credits", "manual", "api"),
    "datagma": ("credits", "manual", "api"),
    # Neither aggregator exposes a balance endpoint at its documented path.
    "overflow:orthogonal": ("cash", "manual", "manual"),
    "overflow:monid": ("cash", "manual", "manual"),
}

# Verified quota/rate facts. A provider can carry both.
_QUOTAS: dict[str, dict] = {
    "blitzapi": {"limit": None, "period": "billing", "resets_at_rule": "account.next_reset_at"},
    "lusha": {"limit": None, "period": "day", "resets_at_rule": "local_midnight"},
    "hunter": {"limit": None, "period": "billing", "resets_at_rule": "account.reset_date"},
    "quickenrich": {"limit": None, "period": "billing", "resets_at_rule": "subscription renewal; no reset timestamp in API"},
    "prospeo": {"limit": None, "period": "billing", "resets_at_rule": "account.next_quota_renewal_date"},
    "aiark": {"limit": 15000, "period": "billing", "resets_at_rule": "monthly subscription; date not reported by API"},
}
_RATE_LIMITS: dict[str, dict] = {
    "orbisearch": {"limit": 15, "window_s": 1, "source": "policy"},
    "enrow": {"limit": 8, "window_s": 1, "source": "policy"},
    # treg's partner key is limited to 1,800 verifications a minute (429 with Retry-After: 60 above that).
    "filtrat": {"limit": 1800, "window_s": 60, "source": "docs"},
    # treg's finder key (its own Filtrat account) is limited to 400 searches a minute.
    "filtrat-finder": {"limit": 400, "window_s": 60, "source": "docs"},
    # The published 60 requests/second is shared across enrichment and result polling. Leave
    # headroom for account checks and manual use of the same key; BYOK bypasses this pace.
    "dropcontact": {"limit": 30, "window_s": 1, "source": "policy"},
    "bloomberry": {"limit": 120, "window_s": 10, "source": "docs"},
    "theirstack": {"limit": 4, "window_s": 1, "source": "docs"},
    # Throttles at about 10 requests a second per key (429 "Request was throttled", Retry-After: 1).
    "forager": {"limit": 5, "window_s": 1, "source": "policy"},
    "descovo": {"limit": 120, "window_s": 60, "source": "docs"},
    # Per account and route, shared by the account's keys; search, discover and count have their own lower buckets.
    # Per key, and Data Legion issues one key per product: 1,000 a minute for enrichment, the
    # lookups and the helpers, run at 90% as Data Legion asks. RateLimit-* headers on every call.
    "datalegion": {"limit": 900, "window_s": 60, "source": "docs"},
    "leewou": {"limit": 20, "window_s": 1, "source": "docs"},  # per key, all routes; each route has its own lower bucket
    "millionphones": {"limit": 300, "window_s": 60, "source": "docs"},  # Pro plan; RateLimit-* headers on every call
    "jobspipe": {"limit": 10, "window_s": 1, "source": "docs"},  # Builder plan; RateLimit-* headers on every call
    "hirebase": {"limit": 100, "window_s": 60, "source": "docs"},  # per key; task reads have their own 600 per 60 s
    "enrichlayer": {"limit": 300, "window_s": 60, "source": "docs"},
    # Agent's entry-tier limit is one request per second. Shared-key smoothing is provider-wide,
    # so Search also uses this conservative pace even though its own allowance is higher.
    "perplexity": {"limit": 1, "window_s": 1, "source": "docs"},
    # /post/engagement consumes two rate-limit units. The provider-wide limiter cannot weight one
    # endpoint and each process keeps its own allowance, so the shared key stays at a conservative
    # two calls/s, below the account's allowance.
    "fetchinio": {"limit": 2, "window_s": 1, "source": "policy"},
    # No published provider-wide limit. The shared-key smoother uses the documented
    # balance-check allowance as a conservative policy ceiling for all routes.
    "sixtyfour": {"limit": 60, "window_s": 60, "source": "policy"},
    "leadocean": {"limit": 200, "window_s": 1, "source": "policy"},
    # The allowance is independent per endpoint; this is the fallback for uncatalogued calls.
    "blitzapi": {"limit": 10, "window_s": 1, "source": "policy"},
    "adyntel": {"limit": 5, "window_s": 1, "source": "docs"},
    # The account default is 80 requests/s and 100k input tokens/s; one long-context request can
    # use most of a second's tokens, so the shared key keeps headroom. BYOK bypasses this pace.
    "typesafe": {"limit": 40, "window_s": 1, "source": "policy"},
    # HLR Lookup caps each customer at 210 concurrent requests and throttles per telephone
    # network, answering 429 (unbilled) above about 200 requests/s. It publishes no per-second
    # quota, so the shared key keeps a conservative pace; BYOK calls bypass this limiter.
    "hlrlookup": {"limit": 50, "window_s": 1, "source": "policy"},
    # The account's allowance for Search requests. Fetch counts URLs and Agent limits concurrency;
    # upstream remains the authority for those differently-shaped limits.
    "tinyfish": {"limit": 1000, "window_s": 60, "source": "policy"},
    # The only platform-served tool is standard single verification, documented at 100/s. Keep
    # the shared key at one quarter of that allowance; BYOK calls bypass this limiter.
    "bounceban": {"limit": 25, "window_s": 1, "source": "docs"},
    # The public allowance is far higher; keep a conservative shared-key pace.
    "zerobounce": {"limit": 25, "window_s": 1, "source": "policy"},
    "datagma": {"limit": 10, "window_s": 1, "source": "docs"},
    # One shared key serves both 5/s enrichment and 1/s search routes. Until smoothing becomes
    # endpoint-aware, protect the stricter search allowance and accept conservative enrichment.
    "prospeo": {"limit": 1, "window_s": 1, "source": "docs"},
    "aiark": {"limit": 5, "window_s": 1, "source": "docs"},
    # The account allows 1,500 requests a minute (search and scrape share it). Pace the shared key at
    # 1,000 so a burst waits briefly instead of collecting 429s; BYOK calls bypass this limiter.
    "crawl4ai": {"limit": 1000, "window_s": 60, "source": "policy"},
    # Provisional: Wiza publishes 30/min for company enrichment, but not for search or autocomplete.
    # Reuse that ceiling provider-wide because smoothing is not endpoint-aware yet. This spaces
    # sequential platform calls by about 2s; the limiter's bounded wait is not a strict quota gate.
    # Relax this after real 429 evidence, or when smoothing can vary by endpoint. BYOK bypasses it.
    "wiza": {"limit": 30, "window_s": 60, "source": "docs"},
    # Ocean.io documents 60/min and 1,000/day for self-serve API access. Pace the shared key at
    # half the minute allowance; the free balance collector observes the separate daily counter.
    "oceanio": {"limit": 30, "window_s": 60, "source": "policy"},
    # The Basic v2 docs set a shared one-request/second default. Several routes are exempt, but
    # provider-wide smoothing cannot express that difference, so shared-key service stays at 1/s.
    "limadata": {"limit": 1, "window_s": 1, "source": "docs"},
    "trestleiq": {"limit": 10, "window_s": 1, "source": "docs"},
    # Development keys allow 100/minute; production keys allow 1,000/minute. Use the lower
    # documented tier until the shared key's environment is verified. Crawl has the same 100/minute
    # ceiling on both tiers, so this provider-wide pace is safe for all four catalog tools.
    "tavily": {"limit": 100, "window_s": 60, "source": "docs"},
    # Most routes allow 200/min; screenshot has a separate 10/min ceiling. This provider-wide
    # spacer is not a strict quota gate, so do not slow every search to screenshot's allowance.
    "search1api": {"limit": 200, "window_s": 60, "source": "docs"},
    "bravesearch": {"limit": 50, "window_s": 1, "source": "docs"},
    # The free Base plan allows up to 20 QPS. Pace the shared key below that ceiling;
    # endpoint-specific Extract URL limits remain enforced by Octen.
    "octen": {"limit": 5, "window_s": 1, "source": "policy"},
    "linkup": {"limit": 10, "window_s": 1, "source": "docs"},
    # Search, Extract and Entity Search each allow 600 requests a minute and share this one bucket;
    # the products with their own allowance are in `_ENDPOINT_RATE_LIMITS`.
    "parallel": {"limit": 600, "window_s": 60, "source": "docs"},
    # Finance Research is 5/s; the other You.com APIs are 10/s. Smoothing is provider-wide.
    "you": {"limit": 5, "window_s": 1, "source": "docs"},
    # GET /account reports 50 queries/s for the current shared account. Pace the platform key to
    # that live account allowance; BYOK bypasses this limiter.
    "serper": {"limit": 50, "window_s": 1, "source": "api"},
    "keenable": {"limit": 10, "window_s": 1, "source": "docs"},
    # Olostep publishes 429 guidance but no numeric general API ceiling, and successful live calls
    # returned no rate-limit headers. Smooth the shared key conservatively until the vendor supplies
    # a contract value or production traffic establishes a safer bound. BYOK bypasses this policy.
    "olostep": {"limit": 5, "window_s": 1, "source": "policy"},
    # Valyu publishes no numeric self-serve limit and successful calls returned no rate headers.
    # This is a shared-key pacing policy, not a claim about the provider's allowance.
    "valyu": {"limit": 5, "window_s": 1, "source": "policy"},
    # Standard's strictest shared submission limit is 100/min for Crawl and Batch Scrape.
    # Scrape, Search and Map allow 500/min; provider-wide smoothing uses the lower ceiling.
    "firecrawl": {"limit": 100, "window_s": 60, "source": "docs"},
    # Spider allows 10,000 core requests/minute by default. Smooth the shared account well below it.
    "spidercloud": {"limit": 100, "window_s": 60, "source": "policy"},
    # Deployment allowance supplied for the shared account. Live responses did not include usable
    # rate headers, so keep the configured 500/min ceiling explicit instead of inferring from them.
    "scrapegraphai": {"limit": 500, "window_s": 60, "source": "policy"},
    # Routing-friendly shared-key pace. The 5,000-request/5h rolling allowance is capacity, not a
    # burst rate; encoding it here would make the spacer add 3.6s before every routed attempt.
    "moltsets": {"limit": 10, "window_s": 1, "source": "policy"},
    # The provider publishes 15-25 requests/s by endpoint family. Use the strictest ceiling while
    # smoothing remains provider-wide. All direct tools are BYOK-only today.
    "openmart": {"limit": 15, "window_s": 1, "source": "docs"},
    "sumble": {"limit": 10, "window_s": 1, "source": "docs"},
    "scrubby": {"limit": 25, "window_s": 1, "source": "docs"},
    "leadsforge": {"limit": 120, "window_s": 60, "source": "headers"},
    "leadmagic": {"limit": 300, "window_s": 60, "source": "docs"},
    "crustdata": {"limit": 30, "window_s": 60, "source": "headers"},
    # The shared account's upgraded level: 100 RPS, honored only on the enterprise node (base_url).
    "tikhub": {"limit": 100, "window_s": 1, "source": "policy"},
    # GetLeads.io's per-account allowance (documented default: 100 a minute), shared by the
    # account's keys; a batch of items is one request. Change this and the GetLeads.io line in
    # `_CONCURRENCY` together when the account's allowance changes.
    "getleadsio": {"limit": 500, "window_s": 60, "source": "policy"},
    # Per key: 120 searches and 120 website checks a minute. Counts have their own line below.
    "embedscan": {"limit": 120, "window_s": 60, "source": "docs"},
}
# Defaults `_RATE_LIMITS` used to carry. A stored policy still holding one of these exactly was
# seeded from it, so `ensure_policies` moves it to the current default; any other value is an
# operator's choice and stays.
_PREVIOUS_RATE_LIMITS: dict[str, tuple[dict, ...]] = {
    "datalegion": ({"limit": 100, "window_s": 60, "source": "docs"},),
    "filtrat": ({"limit": 600, "window_s": 60, "source": "docs"},
                {"limit": 900, "window_s": 60, "source": "docs"},
                {"limit": 1200, "window_s": 60, "source": "docs"},
                {"limit": 1500, "window_s": 60, "source": "docs"}),
    "filtrat-finder": ({"limit": 110, "window_s": 60, "source": "docs"},
                       {"limit": 250, "window_s": 60, "source": "docs"}),
    "getleadsio": ({"limit": 100, "window_s": 60, "source": "docs"},
                   {"limit": 300, "window_s": 60, "source": "policy"}),
    "tinyfish": ({"limit": 30, "window_s": 60, "source": "docs"},
                 {"limit": 100, "window_s": 60, "source": "account"}),
}
# An endpoint whose upstream allowance differs from its provider's has its own bucket here. It
# replaces the provider entry for that endpoint and does not draw from the provider's bucket.
_ENDPOINT_RATE_LIMITS: dict[str, dict] = {
    # EmbedScan allows a key 60 counts a minute, apart from its paid calls.
    "embedscan.companies.tech_stack.users.count": {"limit": 60, "window_s": 60, "source": "docs"},
    # Reading a running check is free and has no limit of its own at EmbedScan.
    "embedscan.companies.tech_stack.check": {"limit": 600, "window_s": 60, "source": "policy"},
    **{f"blitzapi.{name}": {"limit": 10, "window_s": 1, "source": "api"} for name in (
        "people.search", "people.employee-finder", "people.waterfall-icp",
        "companies.search", "companies.tam-by-jobs", "companies.tam-by-people",
        "jobs.search", "jobs.company", "people.enrich", "people.email.find",
        "people.phone.find", "people.email.reverse", "people.phone.reverse",
        "companies.enrich", "companies.domain-to-linkedin", "companies.linkedin-to-domain",
        "companies.employees.by-country", "companies.employees.by-department",
    )},
    # Email Verifier publishes no limit; its 429s carry x-ratelimit-limit 20 per minute, far below
    # the documented 1,000/min for other APIs. A provider-wide 20/min would slow every other route.
    "contactout.people.email.verify": {"limit": 20, "window_s": 60, "source": "headers"},
    # Data Legion allows searches and plain-English discovery 50 a minute per key, run at 90%.
    **{f"datalegion.{name}{tier}": {"limit": 45, "window_s": 60, "source": "docs"}
       for name in ("people.search", "people.search.natural_language")
       for tier in (".premium-contact", ".premium-no-contact", ".base-contact", ".base")},
    **{f"datalegion.{name}{tier}": {"limit": 45, "window_s": 60, "source": "docs"}
       for name in ("companies.search", "companies.search.natural_language") for tier in (".premium", ".base")},
    # Leewou's per-key buckets a second, below its 20 for all routes.
    **{f"leewou.{name}": {"limit": limit, "window_s": 1, "source": "docs"} for name, limit in (
        ("creators.search", 3), ("creators.lookalike", 3), ("creators.profile", 5),
        ("creators.analytics", 2), ("creators.profile.contacts", 2), ("creators.post.details", 3),
        ("creators.post.details.comments", 3), ("creators.post.details.transcript", 3),
    )},
    # Virlo counts each endpoint on its own: these allow 50 or 60 a minute, the rest 10,000 a day.
    **{f"virloai.{name}": {"limit": 50, "window_s": 60, "source": "headers"} for name in (
        "shortform.videos.top", "shortform.hashtags.stats", "shortform.hashtag.performance",
        "shortform.trends.topics", "shortform.trends.topics.history",
    )},
    **{f"virloai.{name}": {"limit": 60, "window_s": 60, "source": "headers"} for name in (
        "shortform.trends.topics.emerging", "shortform.trends.formats", "shortform.format.detail",
        "shortform.search.videos", "creators.search",
    )},
    # Company pages on treg's finder key have their own allowance, apart from finder searches.
    "filtrat-finder.companies.enrich": {"limit": 600, "window_s": 60, "source": "docs"},
    # MillionPhones counts /verifyEmail apart from its other routes; treg's account allows it 2,500
    # a minute, while the other routes share the provider's 300.
    "millionphones.people.email.verify": {"limit": 2500, "window_s": 60, "source": "policy"},
    # Parallel counts each product on its own, and does not count a research task's reads at all.
    **{f"parallel.{name}": {"limit": limit, "window_s": 60, "source": "docs"} for name, limit in (
        ("web.search.images", 600), ("web.places.search", 300), ("web.search.products", 120),
        ("travel.flights.search", 120), ("travel.hotels.search", 120), ("web.research", 2000),
    )},
    **{f"parallel.web.research.{name}": {"limit": 2000, "window_s": 60, "source": "policy"}
       for name in ("status", "result")},
}
# Endpoints whose upstream allowance is one they share with each other and not with the rest of the
# provider: one bucket, which replaces the provider entry for every endpoint listed.
_ENDPOINT_RATE_FAMILIES: dict[str, dict] = {
    # Hunter counts its three enrichment routes as one API: 15 requests a second and 500 a minute.
    "hunter.enrichment": {"limit": 450, "window_s": 60, "source": "docs", "endpoints": (
        "hunter.people.enrich", "hunter.combined-find", "hunter.companies.enrich")},
}

# Calls in progress a provider allows on treg's own key (domain/capacity/fair_share.py shares them
# between teams; BYOK calls bypass it). Only providers that publish or report such a cap belong here.
# A cap the sweep read from the account (`LatestState.concurrency`) replaces the one here.
_CONCURRENCY: dict[str, int] = {
    # The key reports its concurrency room in every answer (usage.remaining_before.concurrent).
    "crawl4ai": 500,
    "hlrlookup": 210,
    # Until the sweep has read the key status API, which reports the account's own limit.
    "litescrape": 100,
    # treg's own conservative setting for the shared account (catalog row `limits`).
    "fishaudio": 5,
    # Filtrat caps verifications in progress on treg's partner key (one more waits up to 10 s, then
    # 503 SERVER_BUSY) and, separately, finder searches on treg's finder key.
    "filtrat": 90,
    "filtrat-finder": 70,
    # A conservative setting, not a published cap: many lists of 1,000 at the same moment can end in
    # a retryable 5xx, which EmbedScan does not charge.
    "embedscan": 10,
    # GetLeads.io publishes no concurrency cap for the account. Add "getleadsio": N here once one
    # is agreed; its request rate is the GetLeads.io line in `_RATE_LIMITS`.
}
# An endpoint family whose in-progress allowance differs from its provider's has its own places
# here, shared by every endpoint listed. They replace the provider's places for those endpoints and
# do not draw from them.
_ENDPOINT_CONCURRENCY: dict[str, dict] = {
    # An EmbedScan check can hold its call open for 25 seconds while it visits websites, so checks
    # have their own places and never hold up a search.
    "embedscan.checks": {"limit": 30, "endpoints": (
        "embedscan.companies.tech_stack", "embedscan.companies.tech_stack.batch")},
    # Company pages on treg's finder key: their own places, so they never hold a finder search's.
    "filtrat-finder.company-pages": {"limit": 20, "endpoints": ("filtrat-finder.companies.enrich",)},
}


def policy_population(configured_keys: set[str] | None = None) -> list[str]:
    """Every account a policy must exist for: each platform-key slot, each further account of one
    (`apollo#b`), and each aggregator."""
    return sorted(set(all_platform_providers()) | set(extra_accounts())
                  | {f"overflow:{a}" for a in AGGREGATORS})


# tikhub is out of overflow scope (429s, auto top-up works, Monid re-shapes
# its responses); scrapecreators is funded, not routed (every aggregator route is ~10× our price);
# agentline acts on a team's own phone numbers and calls, computesdk on its own sandboxes, which no
# other provider holds.
_NO_OVERFLOW = frozenset({"tikhub", "scrapecreators", "agentline", "computesdk"})


def default_policy(provider: str, *, has_key: bool) -> CapacityPolicy:
    base = split_account(provider)[0]
    ctype, funding, source = _KNOWN.get(base, ("unknown", "unknown", "none"))
    if base in NO_BALANCE_API and source == "api":
        source = "manual"
    return CapacityPolicy(
        provider=provider, capacity_type=ctype, funding_mode=funding, source=source,
        auto_funding_enabled=funding == "auto_recharge", enabled=has_key,
        overflow_allowed=base not in _NO_OVERFLOW,
        quota=_QUOTAS.get(base), rate_limit=_RATE_LIMITS.get(base),
    )


async def ensure_policies(db: AsyncSession, *, has_key) -> list[str]:
    """Insert a policy row for every account that lacks one; never overwrite a hand-edited row.
    A row whose rate limit is still a default this file shipped before (`_PREVIOUS_RATE_LIMITS`)
    was seeded, not edited, so it moves to today's default.
    Returns the providers whose imported policy is still `unknown` — the list a person must classify.
    `has_key(provider) -> bool` says whether the env carries a credential for the slot."""
    from sqlalchemy import select
    rows = list((await db.execute(select(CapacityPolicy))).scalars())
    for row in rows:
        base = split_account(row.provider)[0]
        if row.rate_limit is not None and row.rate_limit in _PREVIOUS_RATE_LIMITS.get(base, ()):
            row.rate_limit = _RATE_LIMITS.get(base)
    existing = {row.provider for row in rows}
    unknown: list[str] = []
    for provider in policy_population():
        if provider in existing:
            continue
        pol = default_policy(provider, has_key=bool(has_key(provider)))
        db.add(pol)
        if pol.capacity_type == "unknown" or pol.funding_mode == "unknown":
            unknown.append(provider)
    return unknown


@dataclass
class LatestState:
    """The published per-provider view — the only capacity fact the call path will ever read."""

    provider: str
    remaining: float | None
    unit: str
    observed_at: datetime | None
    confidence: str
    exhausted_until: datetime | None = None
    runway_days: float | None = None  # filled by step C's forecast; None until then
    health: str = "unknown"          # ok | low | exhausted | stale | unknown
    note: str = ""
    rate_limit: dict | None = None   # {"limit", "window_s", "source"} from the policy, for smoothing
    concurrency: int | None = None   # calls in progress the account itself reports it allows
    concurrency_at: datetime | None = None  # when the account last reported it

    def to_json(self) -> dict:
        return {
            "provider": self.provider, "remaining": self.remaining, "unit": self.unit,
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "confidence": self.confidence,
            "exhausted_until": self.exhausted_until.isoformat() if self.exhausted_until else None,
            "runway_days": self.runway_days, "health": self.health, "note": self.note,
            "rate_limit": self.rate_limit, "concurrency": self.concurrency,
            "concurrency_at": self.concurrency_at.isoformat() if self.concurrency_at else None,
        }

    @classmethod
    def from_json(cls, d: dict) -> "LatestState":
        def _dt(v):
            return datetime.fromisoformat(v) if v else None
        return cls(provider=d["provider"], remaining=d.get("remaining"), unit=d.get("unit", ""),
                   observed_at=_dt(d.get("observed_at")), confidence=d.get("confidence", "stale"),
                   exhausted_until=_dt(d.get("exhausted_until")), runway_days=d.get("runway_days"),
                   health=d.get("health", "unknown"), note=d.get("note", ""),
                   rate_limit=d.get("rate_limit"), concurrency=d.get("concurrency"),
                   concurrency_at=_dt(d.get("concurrency_at")))

    def current_concurrency(self, now: datetime | None = None) -> int | None:
        """The account's own reported cap, or None when it never gave one or not since STALE_AFTER."""
        if not self.concurrency or self.concurrency_at is None:
            return None
        return self.concurrency if (now or utcnow_naive()) - self.concurrency_at <= STALE_AFTER else None

    def is_exhausted(self, now: datetime | None = None) -> bool:
        if self.exhausted_until is None:
            return False
        return (now or utcnow_naive()) < self.exhausted_until


STALE_AFTER = timedelta(hours=6)
# A balance below a hundredth of the account's own unit is float dust, not a balance: a spent
# fractional-credit pool (Icypeas) reads a few millionths while every paid route refuses, and
# `<= 0` never fires. No route bills that little, in credits or in USD.
EMPTY_BELOW = 0.01

_DRAIN_BELOW: dict[str, float] = {
    "apollo": 5000,
}


def latest_state(policy: CapacityPolicy, snap: CapacitySnapshot | None,
                 now: datetime | None = None) -> LatestState:
    """Pure: the state one snapshot implies. A missing/failed/old snapshot is `stale`, never
    exhausted — stale must not refuse calls (plan §4.1: blocking fires on confirmed signals only).
    `remaining < EMPTY_BELOW` on an exact observation IS a confirmed signal: exhausted until `resets_at`
    when the meter resets, else until the next sweep can prove otherwise (STALE_AFTER)."""
    now = now or utcnow_naive()
    rl = policy.rate_limit
    if snap is None:
        return LatestState(policy.provider, None, "", None, "stale", health="unknown",
                           note="no observation yet", rate_limit=rl)
    if snap.confidence == "informational" and not snap.error:
        old = now - snap.observed_at > STALE_AFTER
        return LatestState(policy.provider, None, snap.unit, snap.observed_at,
                           "stale" if old else "informational", health="stale" if old else "unknown",
                           note=snap.note, rate_limit=rl)
    if snap.error or snap.remaining is None:
        return LatestState(policy.provider, None, snap.unit, snap.observed_at, "stale",
                           health="stale", note=snap.error or snap.note, rate_limit=rl)
    if now - snap.observed_at > STALE_AFTER:
        return LatestState(policy.provider, snap.remaining, snap.unit, snap.observed_at, "stale",
                           health="stale", note="last observation older than 6h", rate_limit=rl)
    if snap.remaining < EMPTY_BELOW:
        until = snap.resets_at or (snap.observed_at + STALE_AFTER)
        return LatestState(policy.provider, snap.remaining, snap.unit, snap.observed_at,
                           snap.confidence, exhausted_until=until, health="exhausted",
                           note=snap.note, rate_limit=rl)
    low = snap.remaining < _DRAIN_BELOW.get(split_account(policy.provider)[0], EMPTY_BELOW)
    return LatestState(policy.provider, snap.remaining, snap.unit, snap.observed_at,
                       snap.confidence, health="low" if low else "ok", note=snap.note, rate_limit=rl)
