"""The signature table (plan §4.1): what an upstream error answer means for OUR account, or that no
account was consulted at all.

One table shared by the sweep, the future call-path trigger and the alerts, so "exhausted" means
one thing everywhere. Pure functions over (provider, status, headers, body).

  balance  — the account is out of money/credits → exhausted until a top-up (no reset time)
  quota    — the period allowance is used up (a 429 wearing quota clothes) → exhausted until reset
  burst    — a genuine rate limit with a short retry-after → smoothed, NEVER exhausted
  unknown  - a 429 we cannot classify and whose body names no capacity phrase → logged for
             classification (treated as burst: never refuse)
  edge_block - the vendor's CDN refused the request's shape before the vendor's code saw it → NEVER
             exhausted, only recorded (so a chart can attribute it to a UA family)
  unrecorded - a 4xx no row matched whose body still names credits/quota/balance → NEVER exhausted,
             only logged/counted: the tripwire for a vendor whose out-of-credit answer is not in
             the table yet
  None     — not a capacity signal at all (caller-caused 4xx, 5xx, success)
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from ...timeutil import utcnow_naive

BURST_MAX_RETRY_AFTER_S = 60

_RESETS = {
    "next_utc_midnight": lambda now: (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0),
}


@dataclass(frozen=True)
class Signature:
    """`provider` "*" matches any provider; `body_regex` is searched case-insensitively. First
    match wins. `resets` names when a quota with no wait header serves again; None leaves it to
    the sweep's account call. `tripwire` marks a plain capacity phrase that arms the `unrecorded`
    tripwire for every other vendor."""
    provider: str
    status: int
    body_regex: str
    kind: str
    resets: str | None = None
    tripwire: bool = False

    def __post_init__(self):
        if self.resets is not None and self.resets not in _RESETS:
            raise ValueError(f"unknown resets {self.resets!r}")


_TABLE: list[Signature] = [
    Signature("enrow", 402, r"insufficient credits", "balance", tripwire=True),
    Signature("filtrat", 402, r"INSUFFICIENT_CREDITS", "balance", tripwire=True),
    # A key whose contract is out answers 402 insufficient_credits with no credits left or
    # is_expired; the same error with credits left means one request asked for more than remain.
    Signature("datalegion", 402, r'"credits_(?:remaining|available)"\s*:\s*0\b|"is_expired"\s*:\s*true', "balance"),
    Signature("filtrat-finder", 402, r"INSUFFICIENT_CREDITS", "balance", tripwire=True),
    Signature("corpoapi", 402, r"free_tier_exhausted", "balance", tripwire=True),
    Signature("corpoapi", 402, r"spend_cap_reached", "balance", tripwire=True),
    Signature("anymailfinder", 402, r"not have enough credits", "balance", tripwire=True),
    Signature("findymail", 402, r"not enough credits", "balance", tripwire=True),
    # MillionPhones documents its out-of-credits answer as a 402 carrying billing_url; no other
    # answer carries that field.
    Signature("millionphones", 402, r"billing_url", "balance", tripwire=True),
    # Upcell: a key it no longer serves is a 429 {"code": 8, "message": "insufficient credits for
    # data enrichment"}; a found number is billed afterwards, so creditBalance can read 0 while it serves.
    Signature("upcell", 429, r"insufficient credits for data enrichment", "balance"),
    Signature("leadsforge", 402, r"insufficient_credits", "balance"),
    # Leewou: past the account's credit limit a billable call is a 402 {"error": {"code":
    # "insufficient_credits", ...}}, refused before any work.
    Signature("leewou", 402, r"insufficient_credits", "balance", tripwire=True),
    # MapsData (dashboard API error codes): a scrape submitted with no Scraping Credits left is a 402
    # {"error": {"code": "lead_limit_reached", ...}}; an unpaid renewal pauses submissions with a
    # 402 org_past_due until it is paid.
    Signature("mapsdata", 402, r"lead_limit_reached", "balance", tripwire=True),
    Signature("mapsdata", 402, r"org_past_due", "balance", tripwire=True),
    Signature("leadocean", 429, r"fair-use pace reached", "quota"),
    # Quantisnow: a key past its plan's monthly calls is a 429 {"error": {"code": "quota_exceeded", ...}};
    # going too fast is a 429 rate_limited. The partner account has no monthly cap.
    Signature("quantisnow", 429, r'"code"\s*:\s*"quota_exceeded"', "quota"),
    Signature("quantisnow", 429, r'"code"\s*:\s*"rate_limited"', "burst"),
    # MobiusEngine.ai Jobs Data: an empty prepaid balance is a 402 {"error": {"code": "insufficient_balance", ...}}.
    Signature("mobiusengine-jobs", 402, r"insufficient_balance", "balance", tripwire=True),
    # Hirebase: a spent monthly meter is a 429 with `X-Billing-Code: limit_exceeded` and "You've reached your
    # plan's included usage of N"; its rate-limit 429 says "Rate limit exceeded" with Retry-After. Meters are
    # per operation (jobs, companies, insights, benchmarks), so lock the endpoint only. A request whose
    # `limit` is larger than what is left ("... only M of your plan's included N remain") does not lock:
    # a smaller request still runs.
    Signature("hirebase", 429, r"only [1-9]\d* of your plan's included", "unknown"),
    Signature("hirebase", 429, r"your plan's included usage|only 0 of your plan's included", "quota"),
    Signature("leadmagic", 402, r"insufficient_credits", "balance"),
    # JobsPipe (openapi ErrorResponse + auth.md + docs usage/rate-limits): spent credits are a 402
    # {"error": "Monthly request quota exceeded", "message": ..., "upgrade_url": ...} with Retry-After
    # to the next UTC month, also once the one-time free grant is gone. A plan-gated feature is a 402
    # too ("Monitors need the Builder package or above"): no account signal. Its per-second and
    # concurrency limits are a 429 "Rate limit exceeded" (Retry-After: 1, or retry_after_seconds: 2).
    Signature("jobspipe", 402, r"monthly request quota exceeded", "balance", tripwire=True),
    Signature("jobspipe", 402, r"need the \w+ package or above", "unknown"),
    Signature("jobspipe", 429, r"rate limit exceeded", "burst"),
    # Bloomberry throttles with HTTP 420 and no error message.
    Signature("bloomberry", 420, "", "burst"),
    # Forager: its per-key throttle is a 429 {"detail": "Request was throttled. Expected available in 1
    # second."} with Retry-After.
    Signature("forager", 429, r"request was throttled", "burst"),
    Signature("thecompaniesapi", 403, r"noCreditsRemaining", "balance", tripwire=True),
    Signature("companyenrich", 402, r"payment required", "balance", tripwire=True),
    Signature("akta", 402, r"insufficient credits", "balance"),
    # AI Ark: an empty credit pool is a 402 {"error": "sorry, you don't have enough credit"}.
    Signature("aiark", 402, r"don't have enough credit", "balance"),
    Signature("lusha", 400, r"reached your credit limit", "balance", tripwire=True),
    # Misses share the 400 status; only this error code means an empty account.
    Signature("prospeo", 400, r'"error_code"\s*:\s*"insufficient_credits"', "balance"),
    # Wiza: an empty credit pool is a 400 {"status": {"code": 400, "message": "Insufficient API
    # credits. You need 2 credits for company enrichment."}}; its other 400s are bad input.
    Signature("wiza", 400, r"insufficient api credits", "balance", tripwire=True),
    # CoinGecko: a lapsed paid plan is a 401 "API subscription deactivated. Please reactivate your
    # account via ..."; a wrong key is a 401 without this phrase.
    Signature("coingecko", 401, r"api subscription deactivated", "balance", tripwire=True),
    # Marketstack: a deactivated account is a 401 naming `inactive_user` ("Permission denied - User
    # not active"); a wrong key is `invalid_access_key`, and on treg's key the injected `access_key`
    # replaces any the caller sends.
    Signature("marketstack", 401, r"inactive_user", "balance", tripwire=True),
    # Dropcontact: an empty credit pool is a 403 {"error": true, "reason": "You submitted 1 valid
    # items but only have 0 credits left"}. A batch larger than a non-zero balance is not empty.
    Signature("dropcontact", 403, r"only have 0 credits left", "balance", tripwire=True),
    # Aviato: a balance below one call's price is a 400 {"message": "Insufficient credits. Need 15,
    # have 1.25."}.
    Signature("aviato", 400, r"insufficient credits\. need [\d.]+, have [\d.]+", "balance"),
    # OrbiSearch: a balance below one call's price is a 403 {"detail": "Insufficient credits: 0
    # available, 0.2 needed"}.
    Signature("orbisearch", 403, r"insufficient credits: [\d.]+ available", "balance"),
    # Scrubby: an empty credit pool is a 403 {"detail": "Insufficient credits."}.
    Signature("scrubby", 403, r"insufficient credits", "balance"),
    # OpenRouter: an account with an unpaid balance is a 403 whose top-level message says it "has an
    # overdue balance". Its other 403s carry the caller's own text (a moderated model's
    # `metadata.flagged_input`, a provider's `metadata.raw`), so only that message is read.
    Signature("openrouter", 403, r'^\s*\{\s*"error"\s*:\s*\{[^{}]*"message"\s*:\s*"[^"]*overdue balance',
              "balance"),
    Signature("predictleads", 402, r"exceeded the monthly request limit", "quota", tripwire=True),
    # PDL meters operations separately: person_identify can run out while enrich still works.
    Signature("pdl", 402, r"hit your account maximum for", "quota", tripwire=True),
    Signature("lusha", 429, r"daily", "quota", resets="next_utc_midnight"),
    Signature("hunter", 429, r"per billing period", "quota"),
    # Hunter answers its per-minute limit with a 403 {"errors": [{"id": "too_many_requests"}]} and `RateLimit-Reset`.
    Signature("hunter", 403, r"too_many_requests", "burst"),
    Signature("apollo", 429, r"per (day|month)|daily|monthly", "quota"),
    # Apollo: an empty credit pool is a 422 {"error": "Insufficient credits. Please upgrade your
    # plan."}. A 422 without the phrase is the caller's validation error.
    Signature("apollo", 422, r"insufficient credits", "balance"),
    # Moz: a spent row quota is a 403 {"error": "The account does not have enough quota remaining for
    # current period.", "data": {"issue": "insufficient-quota"}} ("quota" alone is not a tripwire
    # word). The period resets on Moz's billing day, which the answer does not name.
    Signature("moz", 403, r"insufficient-quota", "quota", tripwire=True),
    # Discovery's allowance is distinct from the shared credit pool.
    # https://docs.influencers.club/guides/error-handling — ordinary burst 429s have Retry-After.
    Signature("influencersclub", 429, r"Discovery API credit limit reached", "quota", tripwire=True),
    # reAPI: an empty prepaid balance is a 402 {"error": {"code": 30001, "message": "Insufficient
    # credits. Required: 13856", ...}} (seen with a request larger than the balance).
    Signature("reapi", 402, r"insufficient credits", "balance"),
    # AnyAPI: a spent wallet or per-key spend cap is a 402. A trial key
    # driven past its cap answers {"error": "trial_cap_reached"}. The funded-wallet body is documented as
    # "insufficient wallet balance" (openapi.json, 402) and not yet observed.
    Signature("anyapi", 402, r"trial_cap_reached|insufficient|spend cap|balance", "balance"),
    # Unlimited Scrapers: an empty wallet is a 402 {"error": {"code": "insufficient_credits", ...}}
    # (unlimitedscrapers.com/docs.md, Billing and responses; documented, not yet observed).
    Signature("unlimitedscrapers", 402, r"insufficient_credits", "balance"),
    Signature("trykitt", 418, r"temporarily throttled", "burst"),
    # A fair-use block is the whole account, lifted only through a support ticket: "Our system thinks
    # your activity may be violating our fair use policy. (CASE 001) Please open a support ticket".
    Signature("trykitt", 418, r"fair use policy", "balance", tripwire=True),
    Signature("trykitt", 402, r"insufficient (?:credits?|funds|balance)|out of credits", "balance"),
    # This API uses 402 for both funds and rate limits. The first matching row wins.
    Signature("trykitt", 402, r"", "unknown"),
    # ContactOut documents this 403 separately from "No access to endpoint".
    # Independent pools: lock only the failed endpoint, never the entire provider.
    # https://api.contactout.com/#errors
    Signature("contactout", 403, r"you're out of credits", "quota", tripwire=True),
    # cloro: a spent credit allowance is a 403 ForbiddenError with `error.code: "INSUFFICIENT_CREDITS"`
    # (OpenAPI 3.1 spec; documented, not yet observed). Its 429s are CONCURRENT_LIMIT_EXCEEDED /
    # RATE_LIMIT_EXCEEDED bursts with X-RateLimit-* headers, never a period quota; the plan
    # allowance resets monthly at `cycleResetsAt` from GET /v1/credits.
    Signature("cloro", 403, r"insufficient_credits", "balance"),
    Signature("crawl4ai", 402, r"no_credit", "balance", tripwire=True),
    Signature("crawl4ai", 402, r"spend_cap|plan_cap", "quota"),
    # A plan's period cap is a 429 naming its window ({"metric": "search", "window_secs": 86400,
    # "retry_after_s": ...}) with Retry-After to its reset; a concurrency cap says "window_secs": 0
    # and a pace limit a short window (60), both bursts. Only the plan's own cap ("... for plan <name>")
    # over a window of 1000 s or more is the account's period; a cap on one client is not.
    Signature("crawl4ai", 429, r'for plan \w+.*"window_secs"\s*:\s*[1-9]\d{3,}', "quota"),
    Signature("crawl4ai", 429, r"", "burst"),
    # Tavily documents distinct custom statuses for the monthly plan allowance and the operator's
    # PAYGO ceiling. Both are quotas: the first resets with the plan period; the second serves again
    # when the operator raises its dashboard limit. Neither is a transient 429 burst.
    Signature("tavily", 432, r"exceeds your plan's set usage limit", "quota", tripwire=True),
    Signature("tavily", 433, r"exceeds the pay-as-you-go limit", "quota", tripwire=True),
    # Icypeas answers an empty credit pool with a 200: {"validationErrors": [{"message":
    # "insufficient_credits", "type": "InsufficientCredits", ...}], "success": false}, on every paid
    # route. The only 2xx row: callers of `classify` that
    # gate on >= 400 would never see it.
    Signature("icypeas", 200, r'"message"\s*:\s*"insufficient_credits"', "balance"),
    # HLR Lookup answers an empty account with a 200 whose `results[0].error` is
    # INSUFFICIENT_CREDIT (its docs; the catalog row's `expect` already keeps it unbilled).
    Signature("hlrlookup", 200, r'"error"\s*:\s*"insufficient_credit"', "balance"),
    # MiniMax answers HTTP 200 with its own code in `base_resp`: 1008 is an empty account balance on
    # every model; 2013 (invalid parameters) is the caller's.
    Signature("minimax", 200, r'"base_resp"\s*:\s*\{[^{}]*"status_code"\s*:\s*1008\b', "balance"),
    # DataForSEO: an account pending verification answers every endpoint with a 403 whose envelope
    # `status_code` is 40104 ("Please verify your account before using the API") until a person
    # verifies it in DataForSEO's dashboard.
    Signature("dataforseo", 403, r'"status_code"\s*:\s*40104\b', "balance"),
    # DataForSEO answers HTTP 200 and puts its own code in `status_code`, on the envelope or on a
    # task: 40200 payment required, 40203 the account's cost limit (a daily or per-minute money
    # ceiling set in its dashboard), 40210 insufficient funds (docs, appendix/errors). All three are
    # the whole account, so the lock is provider-wide; the probe lifts it on the first 2xx.
    Signature("dataforseo", 200, r'"status_code"\s*:\s*402(?:00|03|10)\b', "balance"),
    # Serpstat answers every method as HTTP 200 JSON-RPC. An exhausted credit pool is
    # {"id": "...", "error": {"code": 32012, "message": "Limits exceeded", "data": null}}.
    # The code is account-wide, so the lock is provider-wide; a team's own key is unchanged.
    Signature("serpstat", 200, r'"code"\s*:\s*32012\b', "balance"),
    # Apify: the account's monthly spend ceiling blocks every Actor run, a 403 {"error": {"type":
    # "platform-feature-disabled", "message": "You've reached your monthly usage limit of $N ..."}}.
    Signature("apify", 403, r"reached your monthly usage limit", "balance", tripwire=True),
    # Apify: a revoked or expired token is a 401 {"error": {"type": "user-or-token-not-found"}}, the
    # same answer a wrong token gets. Apify also reads a `token` query parameter, and every Apify row
    # refuses one on treg's key, so only treg's token can reach Apify there.
    Signature("apify", 401, r'"type"\s*:\s*"user-or-token-not-found"', "balance"),
    # Tomba: a route's spent allowance is a 429 "You have reached your usage limit", with no Retry-After.
    Signature("tomba", 429, r"reached your usage limit", "quota", tripwire=True),
    # Fish Audio: too many requests in flight is a 429 "exceeded your current concurrency limit", no Retry-After.
    Signature("fishaudio", 429, r"concurrency limit", "burst"),
    # Icypeas: its per-minute limit is a 429 "exceeded the max number of requests per minute", no Retry-After.
    Signature("icypeas", 429, r"max number of requests per minute", "burst"),
    # AgentLine: an empty wallet is a 402 {"detail": {"error": "insufficient_balance", ...}}, a UK
    # number it cannot pay for a 402 uk_wallet_insufficient. Every team sub-account spends the main
    # account's wallet, so either one is the whole account.
    Signature("agentline", 402, r"insufficient_balance", "balance", tripwire=True),
    Signature("agentline", 402, r"uk_wallet_insufficient", "balance", tripwire=True),
    Signature("*", 402, r"", "balance"),
]

# The `unrecorded` tripwire's vocabulary: generic capacity nouns plus every row's `tripwire`
# phrase, so recording one vendor's wording arms the tripwire for every other. A row's regex
# never joins by itself: anyapi's `insufficient|balance` would flag "insufficient parameters", a
# caller's error echoed back, and the 429 rows carry period words like "daily".
_GENERIC_PHRASES = (
    r"insufficient[ _]credits?", r"insufficient (?:credits?|balance|funds)", r"out of credits?",
    r"credits? (?:exhausted|remaining|left)",
    r"(?:account |api |credit )?(?:balance|quota)(?: (?:has been|is|was))? (?:exceeded|reached|exhausted|limit)",
    r"upgrade your plan", r"\w*(?:not|n['’]t) have enough (?:credits?|quota)",
)
CAPACITY_PHRASES = _GENERIC_PHRASES + tuple(sig.body_regex for sig in _TABLE if sig.tripwire)
_UNRECORDED = re.compile(r"\b(?:" + "|".join(f"(?:{p})" for p in CAPACITY_PHRASES) + r")\b", re.IGNORECASE)


@dataclass(frozen=True)
class Signal:
    kind: str                    # balance | quota | burst | unknown | edge_block | unrecorded
    resets_at: datetime | None   # when the account serves again, if the provider told us
    retry_after_s: int | None    # for burst: how long the provider asked us to wait
    detail: str = ""
    signature: bool = False      # a row of the table matched, not a generic fallback


def _header(headers, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, "get"):
        v = headers.get(name)
        return None if v is None else str(v)
    wanted = name.lower().encode("latin-1")
    for k, v in headers:
        if k.lower() == wanted:
            return v.decode("latin-1")
    return None


_DURATION = re.compile(r"(?:(-?\d+) days?, *)?(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)")
_MAX_WAIT_S = 366 * 86400


def _seconds(value: str) -> float | None:
    try:
        n = float(value)
    except ValueError:
        return None
    return n if math.isfinite(n) else None


def _delay_or_date(value: str, now: datetime) -> float | None:
    """`Retry-After`: delta seconds or an HTTP-date (RFC 9110), or a timedelta-style
    `[D day(s), ]HH:MM:SS` duration."""
    n = _seconds(value)
    if n is not None:
        return n
    m = _DURATION.fullmatch(value.strip())
    if m:
        days, h, mi, sec = m.groups()
        return int(days or 0) * 86400 + int(h) * 3600 + int(mi) * 60 + float(sec)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return (when - now).total_seconds()


def _reset(value: str, now: datetime) -> float | None:
    """`RateLimit-Reset` / `X-RateLimit-Reset`: anything over a year is an epoch, else seconds from now."""
    n = _seconds(value)
    if n is None:
        return None
    return n - now.replace(tzinfo=timezone.utc).timestamp() if n > 365 * 86400 else n


_WAIT_HEADERS = (("retry-after", _delay_or_date), ("ratelimit-reset", _reset), ("x-ratelimit-reset", _reset))


def _retry_after(headers, now: datetime) -> int | None:
    """Seconds until the provider serves again, rounded up, from the first wait header that parses
    to at most a year; past is 0."""
    for name, parse in _WAIT_HEADERS:
        value = _header(headers, name)
        wait = None if value is None else parse(value, now)
        if wait is not None and wait <= _MAX_WAIT_S:
            return max(0, math.ceil(wait))
    return None


_CF_1XXX = re.compile(r"cloudflare-1xxx-errors|error 10\d\d: access denied")


def _edge_block(status: int, headers, text_l: str) -> bool:
    """Never the User-Agent: Cloudflare's `cf-mitigated` marker, its HTML block page where the
    vendor's app would have answered JSON, or its 1xxx problem-JSON (error 1010 is the browser
    signature block)."""
    if status in (403, 503) and _header(headers, "cf-mitigated") is not None:
        return True
    if status != 403:
        return False
    if ("cloudflare" in (_header(headers, "server") or "").lower()
            and "text/html" in (_header(headers, "content-type") or "").lower()):
        return True
    return _CF_1XXX.search(text_l) is not None


def classify(provider: str, status: int, headers=None, body: bytes | str = b"",
             now: datetime | None = None) -> Signal | None:
    """The capacity meaning of one upstream answer, or None when it has none."""
    now = now or utcnow_naive()
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or "")
    text_l = text.lower()
    provider = (provider or "").lower()
    if _edge_block(status, headers, text_l):  # before the table: a block page carries no vendor body to match
        return Signal("edge_block", None, None, detail=text[:120])
    for sig in _TABLE:
        if sig.status != status or sig.provider not in ("*", provider):
            continue
        if sig.body_regex and not re.search(sig.body_regex, text, re.IGNORECASE):
            continue
        return Signal(sig.kind, _quota_reset(sig, headers, now),
                      _retry_after(headers, now) if sig.kind == "burst" else None, detail=text[:120],
                      signature=True)
    if status == 429:
        wait = _retry_after(headers, now)
        if wait is not None and wait <= BURST_MAX_RETRY_AFTER_S:
            return Signal("burst", None, wait, detail=text[:120])
        if wait is not None:  # the provider named a long wait: a period allowance, not a burst
            return Signal("quota", now + timedelta(seconds=wait), None, detail=text[:120])
    if 400 <= status < 500 and status not in (401, 404):  # 401 is the key, 404 the resource
        m = _UNRECORDED.search(text)
        if m:  # detail is the PHRASE, never the body: a vendor's error often echoes the request back
            return Signal("unrecorded", None, None, detail=m.group(0).lower())
    if status == 429:
        return Signal("unknown", None, None, detail=text[:120])
    return None


def _quota_reset(sig: Signature, headers, now: datetime) -> datetime | None:
    if sig.kind != "quota":
        return None
    wait = _retry_after(headers, now)
    if wait is not None:
        return now + timedelta(seconds=wait)
    if sig.resets is not None:
        return _RESETS[sig.resets](now)
    return None


EXHAUSTING_KINDS = ("balance", "quota")


def is_exhausting(signal: Signal | None) -> bool:
    """Does this signal mark the account exhausted? Only confirmed balance/quota signatures do;
    burst, unknown, edge_block and unrecorded never refuse a call (plan §4.1)."""
    return signal is not None and signal.kind in EXHAUSTING_KINDS
