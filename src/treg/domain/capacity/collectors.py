"""The free balance / quota collectors for every provider treg holds a platform key for.

Moved unchanged from `scripts/provider_balances.py` (the script is now a thin CLI over this
module). Each collector is `coroutine(client, key) -> {"value", "unit", "note"}`: the provider's
own free account/limits call, never a metered one, so a sweep can run as often as it likes.

Pure collection: nothing here touches the database or the request path. The worker sweep
(`treg.domain.capacity.sweep`) turns these dicts into `CapacitySnapshot` rows.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from decimal import Decimal, InvalidOperation

import httpx

from ...config import TREG_USER_AGENT, get_settings, platform_setting_name

# provider → coroutine(client, key) → {"value": float|None, "unit": str, "note": str}.
# `unit` says what the number IS ("USD", "credits", "units left", "rows used") — the one lesson of
# collecting these: only DataForSEO and TikHub speak dollars; everyone else meters something else.


async def _get(c: httpx.AsyncClient, url: str, **kw) -> dict:
    r = await c.get(url, **kw)
    r.raise_for_status()
    return r.json()


async def _everyinfra(c, key):
    d = await _get(c, "https://api.everyinfra.com/api/v1/account",
                   headers={"Authorization": f"Bearer {key}"})
    balance = d.get("balance") if isinstance(d, dict) else None
    # EveryInfra includes both paid and bonus funds in total_usd.
    total = balance.get("total_usd") if isinstance(balance, dict) else None
    return {"value": _balance(total, "EveryInfra"), "unit": "USD", "note": ""}


async def _orbisearch(c, key):
    d = await _get(c, "https://api.orbisearch.com/v1/credits",
                   headers={"X-API-Key": key})
    balance = _finite(d.get("credits")) if isinstance(d, dict) else None
    if balance is None or balance < 0:
        raise ValueError("OrbiSearch returned no valid credit balance")
    return {"value": balance, "unit": "credits", "note": "prepaid credit balance"}


async def _airscale(c, key):
    # The balance route is a free POST; a library User-Agent is refused by Airscale's firewall.
    r = await c.post("https://api.airscale.io/v1/credits", json={},
                     headers={"Authorization": f"Bearer {key}", "User-Agent": TREG_USER_AGENT})
    r.raise_for_status()
    d = r.json()
    body = d.get("response") if isinstance(d, dict) else None
    balance = _finite(body.get("credits")) if isinstance(body, dict) else None
    if balance is None or balance < 0:
        raise ValueError("Airscale returned no valid credit balance")
    return {"value": balance, "unit": "credits", "note": "plan credit balance"}


async def _scrappa(c, key):
    # Free account read (X-Credits-Charged: 0). `balance` is the usable credits: free, subscription
    # and purchased packs together.
    d = await _get(c, "https://scrappa.co/api/account/usage",
                   headers={"X-API-KEY": key})
    balance = _finite(d.get("balance")) if isinstance(d, dict) else None
    if balance is None or balance < 0:
        raise ValueError("Scrappa returned no valid credit balance")
    return {"value": balance, "unit": "credits", "note": "usable credit balance"}


def _finite(raw):
    """A finite JSON number, sign kept; None for anything else (Booleans and strings included)."""
    return raw if type(raw) in (int, float) and math.isfinite(raw) else None


def _overdrawn(row: dict) -> dict:
    """An `OVERDRAFT_SERVED` reading at or past zero: informational, so it never refuses calls."""
    return {**row, "informational": True, "overdrawn": True,
            "note": "; ".join(filter(None, (
                row.get("note"), "informational: overdrawn, the vendor still serves and bills the overage")))}


async def _dataforseo(c, key):
    d = await _get(c, "https://api.dataforseo.com/v3/appendix/user_data",
                   headers={"Authorization": f"Basic {key}"})
    money = (d.get("tasks") or [{}])[0].get("result", [{}])[0].get("money", {})
    return {"value": money.get("balance"), "unit": "USD", "note": ""}


async def _tikhub(c, key):
    d = await _get(c, "https://api.tikhub.io/api/v1/tikhub/user/get_user_info",
                   headers={"Authorization": f"Bearer {key}"})
    return {"value": (d.get("user_data") or {}).get("balance"), "unit": "USD", "note": ""}


async def _tinyfish(c, key):
    d = await _get(c, "https://agent.tinyfish.ai/v1/wallet",
                   headers={"X-API-Key": key})
    raw = d.get("available_balance")
    try:
        balance = Decimal(str(raw)) if not isinstance(raw, bool) and raw is not None else None
    except InvalidOperation:
        balance = None
    if balance is None or not balance.is_finite() or balance < 0:
        raise ValueError("TinyFish wallet returned an invalid available_balance")
    reload_state = d.get("auto_reload")
    if isinstance(reload_state, dict) and isinstance(reload_state.get("state"), str):
        note = f"vendor auto-reload {reload_state['state']}"
    elif reload_state is True:
        note = "vendor auto-reload enabled"
    elif reload_state is False:
        note = "vendor auto-reload not enabled"
    else:
        note = "vendor auto-reload state unavailable"
    return {"value": float(balance), "unit": str(d.get("currency") or "USD").upper(),
            "note": note}


async def _agentline(c, key):
    d = await _get(c, "https://api.agentline.cloud/v1/billing/balance",
                   headers={"Authorization": f"Bearer {key}"})
    raw = d.get("balance") if isinstance(d, dict) else None
    try:
        balance = Decimal(str(raw)) if not isinstance(raw, bool) and raw is not None else None
    except (InvalidOperation, ValueError):
        balance = None
    if balance is None or not balance.is_finite() or balance < 0:
        raise ValueError("AgentLine returned no valid balance")
    return {"value": float(balance), "unit": str(d.get("currency") or "USD").upper(),
            "note": "prepaid wallet of the main account, which pays for every team sub-account"}


async def _computesdk(c, key):
    d = await _get(c, "https://platform.computesdk.com/api/v1/billing/balance",
                   headers={"Authorization": f"Bearer {key}"})
    balance, held = (d.get(name) if isinstance(d, dict) else None for name in ("balanceMicroUsd", "heldMicroUsd"))
    if any(isinstance(raw, bool) or not isinstance(raw, (int, float)) for raw in (balance, held)):
        raise ValueError("ComputeSDK returned no valid balance")
    return {"value": balance / 1_000_000, "unit": "USD",
            "note": f"prepaid credit; ${held / 1_000_000:.2f} of it held for running sandboxes"}


async def _fishaudio(c, key, cred):
    workspace_id = cred("platform_fishaudio_workspace_id").strip()
    if not workspace_id:
        return {
            "value": None,
            "unit": "USD",
            "note": "TREG_PLATFORM_FISHAUDIO_WORKSPACE_ID is not configured; "
                    "the unscoped route reports a separate personal wallet and is not used",
        }
    d = await _get(
        c,
        "https://api.fish.audio/wallet/self/api-credit",
        headers={"Authorization": f"Bearer {key}"},
        params={"team_id": workspace_id},
    )
    raw = d.get("credit") if isinstance(d, dict) else None
    try:
        credit = Decimal(str(raw)) if not isinstance(raw, bool) and raw is not None else None
    except (InvalidOperation, ValueError):
        credit = None
    value = float(credit) if credit is not None and credit.is_finite() and credit >= 0 else None
    return {
        "value": value,
        "unit": "USD",
        "note": "Workspace API-credit balance; funding and top-ups are operator-managed",
    }


async def _search1api(c, key):
    d = await _get(c, "https://api.search1api.com/usage",
                   headers={"Authorization": f"Bearer {key}"})
    balance = d.get("usage") if isinstance(d, dict) else None
    if type(balance) is not int or balance < 0:
        raise ValueError("Search1API returned no valid credit balance")
    return {"value": balance, "unit": "credits", "note": "prepaid account balance"}


async def _tavily(c, key):
    d = await _get(c, "https://api.tavily.com/usage",
                   headers={"Authorization": f"Bearer {key}"})

    def remaining(meter, used_name, limit_name):
        used, limit = meter.get(used_name), meter.get(limit_name)
        if (isinstance(used, (int, float)) and not isinstance(used, bool)
                and isinstance(limit, (int, float)) and not isinstance(limit, bool)
                and math.isfinite(float(used)) and math.isfinite(float(limit))
                and used >= 0 and limit >= 0):
            return max(0, limit - used)
        return None

    meter = d.get("key") or {}
    key_remaining = remaining(meter, "usage", "limit")
    if key_remaining is not None:
        return {"value": key_remaining, "unit": "API credits",
                "note": f"key usage {meter['usage']:g} of {meter['limit']:g}; account pools are informational"}
    # A key with no configured per-key cap returns `limit: null` even though its account plan has a
    # finite pool. That is the normal shape of an unrestricted Tavily key, not an unknown balance.
    account = d.get("account") or {}
    plan = remaining(account, "plan_usage", "plan_limit")
    paygo = remaining(account, "paygo_usage", "paygo_limit")
    known = [value for value in (plan, paygo) if value is not None]
    if known:
        pools = ", ".join(name for name, value in (("plan", plan), ("PAYGO", paygo))
                          if value is not None)
        return {"value": sum(known), "unit": "API credits",
                "note": f"key has no finite cap; remaining {pools} account pool(s)"}
    return {"value": None, "unit": "API credits",
            "note": "Usage response did not contain a finite key or account limit"}


async def _serper(c, key):
    d = await _get(c, "https://google.serper.dev/account",
                   headers={"X-API-KEY": key})
    raw = d.get("balance") if isinstance(d, dict) else None
    try:
        balance = Decimal(str(raw)) if not isinstance(raw, bool) and raw is not None else None
    except (InvalidOperation, ValueError):
        balance = None
    if balance is None or not balance.is_finite() or balance < 0:
        raise ValueError("Serper account returned an invalid balance")
    rate = d.get("rateLimit")
    rate_note = (f"account rate limit {rate:g} queries/s"
                 if isinstance(rate, (int, float)) and not isinstance(rate, bool)
                 and math.isfinite(float(rate)) and rate >= 0
                 else "account rate limit unavailable")
    return {"value": float(balance), "unit": "credits", "note": rate_note}


async def _searchapi(c, key):
    d = await _get(c, "https://www.searchapi.io/api/v1/me",
                   headers={"Authorization": f"Bearer {key}"})
    account = d.get("account") if isinstance(d, dict) else None
    raw = account.get("remaining_credits") if isinstance(account, dict) else None
    if type(raw) is not int or raw < 0:
        raise ValueError("SearchApi account returned an invalid remaining_credits")
    return {"value": raw, "unit": "credits", "note": "monthly plan searches left"}


async def _litescrape(c, key):
    d = await _get(c, "https://api.litescrape.com/api/keys/status",
                   headers={"Authorization": f"Bearer {key}"})
    raw = d.get("remaining_calls")
    if type(raw) is not int or raw < 0:
        raise ValueError("Litescrape status returned an invalid remaining_calls")
    limit = d.get("concurrency_limit")
    if type(limit) is not int or limit <= 0:
        return {"value": raw, "unit": "calls", "note": "concurrency limit unavailable"}
    return {"value": raw, "unit": "calls", "note": f"concurrency limit {limit}", "concurrency": limit}


async def _olostep(c, key):
    # Free authenticated account read. `credits` is the authoritative sum of unexpired lots;
    # endpoint responses report their own `credits_consumed`, which settlement handles separately.
    d = await _get(c, "https://api.olostep.com/user/credits/info",
                   headers={"Authorization": f"Bearer {key}"})
    subscription = d.get("active_subscription") or {}
    plan = subscription.get("display_name") or subscription.get("id") or "unknown"
    allowed = d.get("allow_usage")
    state = "allowed" if allowed is True else "blocked" if allowed is False else "unknown"
    return {"value": d.get("credits"), "unit": "credits",
            "note": f"plan {plan}; usage {state}"}


async def _firecrawl(c, key):
    d = await _get(c, "https://api.firecrawl.dev/v2/team/credit-usage",
                   headers={"Authorization": f"Bearer {key}"})
    data = d.get("data") if isinstance(d, dict) else None
    remaining = _finite(data.get("remainingCredits")) if isinstance(data, dict) else None
    if not isinstance(d, dict) or d.get("success") is not True or remaining is None:
        raise ValueError("Firecrawl returned no valid remaining-credit balance")
    return {"value": remaining, "unit": "credits",
            "note": f"billing period ends {data.get('billingPeriodEnd') or 'unknown'}"}


async def _spidercloud(c, key):
    d = await _get(c, "https://api.spider.cloud/data/credits",
                   headers={"Authorization": f"Bearer {key}"})
    data = d.get("data") if isinstance(d, dict) else None
    raw = data.get("credits") if isinstance(data, dict) else None
    try:
        credits = Decimal(raw) if isinstance(raw, (str, int, float)) and not isinstance(raw, bool) else None
    except (InvalidOperation, ValueError):
        credits = None
    if credits is None or not credits.is_finite() or credits < 0:
        raise ValueError("Spider returned no valid credit balance")
    return {"value": float(credits / Decimal(10_000)), "unit": "USD",
            "note": "Pay-as-you-go balance; Spider reports 10,000 API credits per USD"}


async def _linkup(c, key):
    d = await _get(c, "https://api.linkup.so/v1/credits/balance",
                   headers={"Authorization": f"Bearer {key}"})
    raw = d.get("balance") if isinstance(d, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
            or not math.isfinite(float(raw)) or raw < 0:
        raise ValueError("Linkup returned no valid USD balance")
    return {"value": float(raw), "unit": "USD", "note": "prepaid credit balance"}


async def _you(c, key):
    d = await _get(c, "https://api.you.com/v1/billing/account_balance",
                   headers={"X-API-Key": key})
    data = d.get("data") if isinstance(d, dict) else None
    attributes = data.get("attributes") if isinstance(data, dict) else None
    raw = attributes.get("balance") if isinstance(attributes, dict) else None
    try:
        cents = Decimal(str(raw)) if raw is not None and not isinstance(raw, bool) else None
    except (InvalidOperation, ValueError):
        cents = None
    if cents is None or not cents.is_finite() or cents < 0:
        raise ValueError("You.com returned no valid account balance")
    return {"value": float(cents / 100), "unit": "USD", "note": "prepaid account balance"}


async def _scrapegraphai(c, key):
    d = await _get(c, "https://v2-api.scrapegraphai.com/api/credits",
                   headers={"SGAI-APIKEY": key})
    raw = d.get("remaining") if isinstance(d, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
            or not math.isfinite(float(raw)) or raw < 0:
        raise ValueError("ScrapeGraphAI returned no valid remaining-credit balance")
    jobs = d.get("jobs") if isinstance(d.get("jobs"), dict) else {}
    crawl, monitor = jobs.get("crawl") or {}, jobs.get("monitor") or {}
    return {
        "value": raw,
        "unit": "credits",
        "note": (
            f"plan {d.get('plan') or 'unknown'}; used {d.get('used', '?')}; "
            f"crawl jobs {crawl.get('used', '?')}/{crawl.get('limit', '?')}; "
            f"monitors {monitor.get('used', '?')}/{monitor.get('limit', '?')}"
        ),
    }


async def _scrapecreators(c, key):
    d = await _get(c, "https://api.scrapecreators.com/v1/account/credit-balance",
                   headers={"x-api-key": key})
    return {"value": d.get("creditCount"), "unit": "credits", "note": ""}


async def _virloai(c, key):
    d = await _get(c, "https://api.virlo.ai/v1/account/balance",
                   headers={"Authorization": f"Bearer {key}"})
    body = d.get("data") if isinstance(d, dict) else None
    credits = _finite(body.get("credits_remaining")) if isinstance(body, dict) else None
    if credits is None or credits < 0:
        raise ValueError("Virlo returned no valid credit balance")
    return {"value": credits, "unit": "credits", "note": "prepaid credits, shared with the Virlo app"}


async def _tastelabs(c, key):
    d = await _get(c, "https://api.tastelabs.com/v2/account", headers={"X-API-Key": key})
    body = d.get("credits") if isinstance(d, dict) else None
    credits = _finite(body.get("balance")) if isinstance(body, dict) else None
    if credits is None or credits < 0:
        raise ValueError("Taste Labs returned no valid credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _serpapi(c, key):
    d = await _get(c, "https://serpapi.com/account.json", params={"api_key": key})
    left = d.get("total_searches_left", d.get("plan_searches_left"))
    return {"value": left, "unit": "searches left",
            "note": f"plan {d.get('plan_id')}, {d.get('this_month_usage')} used this month"}


async def _moz(c, key):
    # Rows CONSUMED this period (there is no remaining-rows call) — trend it against the plan size.
    r = await c.post("https://api.moz.com/v2/usage_data",
                     headers={"Authorization": f"Basic {key}"}, json={})
    r.raise_for_status()
    return {"value": r.json().get("rows_consumed"), "unit": "rows USED this period",
            "note": "Moz reports usage, not remaining — compare against the plan's row quota"}


async def _seranking(c, key):
    # Two pools: the monthly subscription bucket AND a non-expiring top-up wallet. The old
    # /account/subscription call only saw the first, reporting "0 left" while 248k sat in the
    # wallet (2026-08-20). /account/credits reports both plus which one is granting access.
    d = await _get(c, "https://api.seranking.com/v1/account/credits",
                   headers={"Authorization": f"Token {key}"})
    t = d.get("totals", {})
    sub, wallet = t.get("subscription", {}), t.get("wallet", {})
    total = (sub.get("remaining") or 0) + (wallet.get("remaining") or 0)
    reason = (d.get("access") or {}).get("primary_reason", "?")
    return {"value": total, "unit": "credits left",
            "note": f"wallet {wallet.get('remaining', 0):,} (non-expiring) + subscription "
                    f"{sub.get('remaining', 0):,}/{sub.get('total', 0):,} (resets "
                    f"{sub.get('expire_at', '?')}); access via {reason}"}


async def _sumble(c, key):
    r = await c.post("https://api.sumble.com/v9/technologies/find",
                     headers={"Authorization": f"Bearer {key}"},
                     json={"query": "treg-nonexistent-probe-20260909"})
    r.raise_for_status()
    doc = r.json()
    remaining = doc.get("credits_remaining") if isinstance(doc, dict) else None
    if type(remaining) is not int or remaining < 0:
        remaining = None
    return {"value": remaining, "unit": "credits",
            "note": "Monthly allowance plus purchased credits; renewal date and auto-top-up state not reported."}


async def _moltsets(c, key):
    r = await c.post("https://api.moltsets.com/api/v1/tools/get_account",
                     headers={"Authorization": f"Bearer {key}",
                              "User-Agent": "treg/1.0 (+https://treg.to)"}, json={})
    r.raise_for_status()
    doc = r.json()
    account = doc.get("results") if isinstance(doc, dict) else None
    if not isinstance(account, dict) or doc.get("status") != "ok":
        raise ValueError("MoltSets account probe returned an invalid response")
    fair_use = account.get("fair_use")
    enrich = fair_use.get("enrich") if isinstance(fair_use, dict) else None
    records = enrich.get("records") if isinstance(enrich, dict) else None
    remaining = []
    if isinstance(records, dict):
        for window in ("5h", "1w"):
            row = records.get(window)
            value = row.get("remaining") if isinstance(row, dict) else None
            if type(value) is int and value >= 0:
                remaining.append(value)
    value = min(remaining) if remaining else None

    def left(kind, meter, window):
        section = fair_use.get(kind) if isinstance(fair_use, dict) else None
        pool = section.get(meter) if isinstance(section, dict) else None
        row = pool.get(window) if isinstance(pool, dict) else None
        return row.get("remaining") if isinstance(row, dict) else None

    return {
        "value": value,
        "unit": "enrichment records",
        "note": f"plan {account.get('plan', '?')}; enrichment records "
                f"{left('enrich', 'records', '5h')}/5h, {left('enrich', 'records', '1w')}/week; "
                f"search records {left('search', 'records', '5h')}/5h, "
                f"{left('search', 'records', '1w')}/week; requests "
                f"{left('enrich', 'requests', '5h')}/5h enrichment, "
                f"{left('search', 'requests', '5h')}/5h search. Phone/token balances are separate "
                "meters and are never substituted for enrichment capacity.",
    }


async def _openmart(c, key):
    d = await _get(c, "https://api.openmart.ai/api/v2/credit-balance",
                   headers={"Authorization": f"Bearer {key}"})
    # Negative is real: Openmart refuses with 402 once spent, so it exhausts like zero.
    balance = _finite(d.get("balance")) if isinstance(d, dict) else None
    period_end = d.get("period_end") if isinstance(d, dict) else None
    return {"value": balance, "unit": "credits",
            "note": f"Monthly subscription balance; current period ends {period_end or 'at the account renewal date'}."}


async def _fundable(c: httpx.AsyncClient, key: str) -> dict[str, object]:
    # GET /api/v1/credits is documented as free and consumes no credits.
    d = await _get(c, "https://www.tryfundable.ai/api/v1/credits",
                   headers={"Authorization": f"Bearer {key}"})
    data = d.get("data") if isinstance(d, dict) else None
    if not isinstance(d, dict) or d.get("success") is not True or not isinstance(data, dict):
        raise ValueError("Fundable returned no valid credit balance")
    unlimited = data.get("is_unlimited")
    if type(unlimited) is not bool:
        raise ValueError("Fundable returned no valid credit balance")
    if unlimited:
        return {"value": None, "unit": "credits", "note": "unlimited API account",
                "informational": True}
    balance = _finite(data.get("total_available"))
    if balance is None or balance < 0:
        raise ValueError("Fundable returned no valid credit balance")
    return {"value": balance, "unit": "credits", "note": "API credit balance"}


async def _harvestapi(c, key):
    d = await _get(c, "https://api.harvestapi.io/users/my-api-user",
                   headers={"X-API-Key": key})
    usage = d.get("usage") if isinstance(d, dict) else None
    remaining = usage.get("balance") if isinstance(usage, dict) else None
    if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 0:
        remaining = None
    return {"value": remaining, "unit": "USD",
            "note": "Prepaid wallet; usage.balance is remaining, user.totalBalance is not. "
                    "Starter: 5 concurrent requests and queue of 10; no RPM cap. "
                    "Auto top-up is managed in HarvestAPI."}


async def _fetchinio(c, key):
    d = await _get(c, "https://api.fetchin.io/api/v1/subscription",
                   headers={"X-API-Key": key})
    remaining = d.get("creditsRemaining") if isinstance(d, dict) else None
    if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 0:
        raise ValueError("Fetchin returned no valid remaining-credit balance")
    rps = d.get("rpsLimit")
    renewal = d.get("renewalDate")
    payg = d.get("paygCreditsRemaining")
    return {
        "value": remaining,
        "unit": "credits",
        "note": (f"plan {d.get('plan', 'unknown')}, status {d.get('status', 'unknown')}; "
                 f"PAYG {payg if type(payg) in (int, float) else 'unknown'}; "
                 f"renews {renewal or 'not scheduled'}; "
                 f"account limit {rps if type(rps) is int else 'unknown'} requests/s"),
    }


async def _sixtyfour(c, key):
    d = await _get(c, "https://api.sixtyfour.ai/check-balance",
                   headers={"x-api-key": key})
    remaining = d.get("credits") if isinstance(d, dict) else None
    if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 0:
        raise ValueError("Sixtyfour returned no valid credit balance")
    return {"value": remaining, "unit": "credits", "note": "Organization credit balance"}


async def _leadocean(c, key):
    d = await _get(c, "https://api.leadocean.io/v1/usage", headers={"x-api-key": key})
    pace = (d.get("data") or {}).get("pace") if isinstance(d, dict) else None
    if not isinstance(pace, dict):
        raise ValueError("LeadOcean returned no pace counters")
    remaining = []
    for group in ("search", "enrich"):
        windows = pace.get(group)
        if not isinstance(windows, list) or not windows:
            raise ValueError(f"LeadOcean returned no {group} counters")
        for window in windows:
            used, limit = window.get("used"), window.get("limit")
            if type(used) is not int or type(limit) is not int or used < 0 or limit < 0:
                raise ValueError("LeadOcean returned an invalid pace counter")
            remaining.append(max(0, limit - used))
    return {"value": min(remaining), "unit": "records", "informational": True,
            "note": "Smallest remaining search/enrichment window; pools are independent"}


async def _blitzapi(c, key):
    d = await _get(c, "https://api.blitz-api.ai/v2/account/key-info",
                   headers={"x-api-key": key})
    remaining = d.get("records_remaining") if isinstance(d, dict) and d.get("valid") is True else None
    if type(remaining) is not int or remaining < 0:
        raise ValueError("BlitzAPI returned no valid remaining-record balance")
    reset = d.get("next_reset_at")
    rps = d.get("max_requests_per_seconds")
    return {"value": remaining, "unit": "records",
            "note": f"Monthly allowance resets {reset if isinstance(reset, str) else 'unknown'}; "
                    f"per-endpoint limit {rps if type(rps) is int else 'unknown'} requests/s"}


async def _hirebase(c, key):
    # Free: GET /v2/billing/usage/summary spends nothing and answers 401 for a bad key. The jobs meter
    # backs the jobs routes only: companies, insights and benchmarks have their own meters. So the count
    # is always informational; a spent meter locks just its endpoint through the 429 signature.
    d = await _get(c, "https://api.hirebase.org/v2/billing/usage/summary", headers={"x-api-key": key})
    meters = d.get("meters") if isinstance(d, dict) else None
    jobs = next((m for m in meters or [] if isinstance(m, dict) and m.get("event_name") == "m_jobs_api_calls"), None)
    left = _finite(jobs.get("remaining")) if jobs else None
    if left is None:
        raise ValueError("Hirebase returned no jobs meter")
    return {"value": max(left, 0), "unit": "jobs left this period", "informational": True,
            "note": f"jobs meter, overage_mode {jobs.get('overage_mode')}; 429 limit_exceeded at the cap when block"}


async def _mobiusengine_jobs(c, key):
    # Free: GET /v1/balance spends nothing and answers 401 for a bad key. A wallet account answers its prepaid
    # dollars; an account on a monthly plan answers mode "plan" and no balance, which is not a usable slot.
    d = await _get(c, "https://jobs-api.arihaan.ai/v1/balance", headers={"x-api-key": key})
    left = _finite(d.get("balance_usd")) if isinstance(d, dict) and d.get("mode") == "wallet" else None
    if left is None or left < 0:
        raise ValueError("MobiusEngine.ai Jobs Data returned no pay-per-job balance")
    return {"value": left, "unit": "USD left",
            "note": "prepaid pay-per-job balance; HTTP 402 insufficient_balance at zero"}


async def _dropleads(c, key):
    d = await _get(c, "https://prime.dropleads.io/api/v2/prime-db/credits/balance",
                   headers={"X-API-Key": key})
    credits = d.get("credits") if isinstance(d, dict) and d.get("success") is True else None
    remaining = credits.get("totalAvailable") if isinstance(credits, dict) else None
    if (type(remaining) not in (int, float) or not math.isfinite(remaining)
            or remaining < 0):
        remaining = None
    subscription = credits.get("subscription") if isinstance(credits, dict) else None
    payg = credits.get("payg") if isinstance(credits, dict) else None
    use_payg = credits.get("usePayg") if isinstance(credits, dict) else None
    return {
        "value": remaining,
        "unit": "credits",
        "note": f"subscription {subscription}, PAYG {payg}, use PAYG {use_payg}; "
                "totalAvailable is the spendable balance",
    }


async def _prospeo(c, key):
    d = await _get(c, "https://api.prospeo.io/account-information",
                   headers={"X-KEY": key})
    response = d.get("response") if isinstance(d, dict) and d.get("error") is False else None
    remaining = response.get("remaining_credits") if isinstance(response, dict) else None
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) \
            or not math.isfinite(remaining) or remaining < 0:
        raise ValueError("Prospeo returned no valid remaining-credit balance")
    return {
        "value": remaining,
        "unit": "credits",
        "note": (f"plan {response.get('current_plan', 'unknown')}, "
                 f"{response.get('used_credits', 'unknown')} used, renews "
                 f"{response.get('next_quota_renewal_date', 'unknown')}"),
    }


async def _aiark(c, key):
    d = await _get(c, "https://api.ai-ark.com/api/developer-portal/v1/payments/credits",
                   headers={"X-TOKEN": key, "Content-Type": "application/json"})
    remaining = d.get("total") if isinstance(d, dict) else None
    if (isinstance(remaining, bool) or not isinstance(remaining, (int, float))
            or not math.isfinite(remaining) or remaining < 0):
        raise ValueError("AI Ark returned no valid remaining-credit balance")
    return {
        "value": remaining,
        "unit": "credits",
        "note": "Monthly subscription credits; unused credits can roll over to twice the allowance",
    }


async def _wiza(c, key):
    d = await _get(c, "https://wiza.co/api/meta/credits",
                   headers={"Authorization": f"Bearer {key}"})
    credits = d.get("credits") if isinstance(d, dict) else None
    remaining = credits.get("api_credits") if isinstance(credits, dict) else None
    if (isinstance(remaining, bool) or not isinstance(remaining, (int, float))
            or not math.isfinite(remaining) or remaining < 0):
        raise ValueError("Wiza returned no valid API credit balance")
    return {
        "value": remaining,
        "unit": "API credits",
        "note": "Prepaid API credits; vendor auto-top-up is not enabled",
    }


async def _getleadsio(c, key):
    # A credit plan answers `credits_remaining`; an Unlimited plan omits it and answers fair-use
    # `daily`/`monthly` windows instead, where the smaller `remaining` is what the account can
    # still serve.
    d = await _get(c, "https://app.getleads.io/api/v1/usage/fair-use",
                   headers={"Authorization": f"Bearer {key}"})
    if not isinstance(d, dict) or d.get("ok") is not True:
        raise ValueError("GetLeads.io returned no valid remaining-credit balance")

    def valid(n):
        return type(n) in (int, float) and math.isfinite(n)

    if "credits_remaining" in d:
        remaining = d["credits_remaining"]
        if not valid(remaining) or remaining < 0:
            raise ValueError("GetLeads.io returned no valid remaining-credit balance")
        return {
            "value": remaining,
            "unit": "credits",
            "note": ("Plan credits: one credit is one returned record or match. "
                     "The separate Live Leads wallet is not included."),
        }
    windows = {name: w for name in ("daily", "monthly")
               if isinstance(w := d.get(name), dict) and valid(w.get("remaining"))}
    if not windows:
        raise ValueError("GetLeads.io returned no valid remaining-credit balance or fair-use window")
    detail = ", ".join(f"{name} {w['remaining']}/{w.get('cap')}" for name, w in windows.items())
    return {"value": max(0, min(w["remaining"] for w in windows.values())),
            "unit": "rows (fair-use)",
            "note": f"Unlimited plan fair-use: {detail}; binding {d.get('binding', '?')}"}


async def _hunter(c, key):
    d = await _get(c, "https://api.hunter.io/v2/account", params={"api_key": key})
    req = (d.get("data") or {}).get("requests", {})
    s, v = req.get("searches", {}), req.get("verifications", {})
    # Use Hunter's own `remaining` — `available - used` goes negative once credit packages are
    # stacked on the plan (used counts lifetime-in-period, available is the pack sum; the dashboard
    # shows `remaining`). Verified 2026-08-26: remaining=25 while available-used=-849.
    cr = req.get("credits", {})
    return {"value": s.get("remaining", s.get("available", 0) - s.get("used", 0)),
            "unit": "searches left",
            "note": f"verifications {v.get('remaining', 0)} left, credits {cr.get('remaining')}, "
                    f"plan {(d.get('data') or {}).get('plan_name')}, "
                    f"resets {(d.get('data') or {}).get('reset_date')}"}


async def _trykitt(c, key):
    d = await _get(c, "https://api.trykitt.ai/credit", headers={"x-api-key": key})
    value = d.get("credits")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return {"value": None, "unit": "USD", "note": "Missing Kitt balance"}
    return {"value": value, "unit": "USD", "note": ""}


async def _contactout(c, key):
    d = await _get(c, "https://api.contactout.com/v1/stats",
                   headers={"token": key, "Accept": "application/json"})
    if not isinstance(d, dict) or d.get("status_code") != 200 or not isinstance(d.get("usage"), dict):
        raise ValueError("ContactOut returned no valid usage stats")
    usage = d["usage"]
    pools = []
    for label, prefix in (("email", ""), ("phone", "phone_"), ("search", "search_")):
        count, quota = usage.get(prefix + "count"), usage.get(prefix + "quota")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (count, quota)):
            raise ValueError("ContactOut returned incomplete credit pools")
        remaining = usage.get(prefix + "remaining")
        if remaining is not None and (isinstance(remaining, bool) or not isinstance(remaining, (int, float))):
            raise ValueError("ContactOut returned invalid remaining credits")
        # Prepaid: quota is remaining already. Postpaid supplies remaining explicitly.
        pools.append(f"{label}: used={count}, quota={quota}" +
                     (f", remaining={remaining}" if remaining is not None else ""))
    # Three non-interchangeable pools cannot become one provider-wide exhaustion number.
    # Pools are independent; the account manager monitors usage and arranges top-ups.
    return {"value": None, "unit": "credit pools", "informational": True,
            "note": "; ".join(pools) + "; informational: independent pools; account-manager-managed top-ups"}


async def _millionverifier(c, key):
    # Free balance probe. Do not add bulk_credits to credits: they can name the same pool.
    try:
        d = await _get(c, "https://api.millionverifier.com/api/v3/credits", params={"api": key})
    except httpx.HTTPError as exc:
        # HTTP errors can include the request URL, which contains the private query key.
        raise ValueError(f"MillionVerifier balance request failed ({type(exc).__name__})") from None
    if not isinstance(d, dict) or d.get("error"):
        raise ValueError("MillionVerifier rejected the balance request")
    credits = d.get("credits")
    if isinstance(credits, bool) or not isinstance(credits, (int, float)) or credits < 0:
        raise ValueError("MillionVerifier returned no valid credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _bounceban(c, key):
    d = await _get(c, "https://api.bounceban.com/v1/account",
                   headers={"Authorization": key})
    credits = d.get("available_credits") if isinstance(d, dict) else None
    if (isinstance(credits, bool) or not isinstance(credits, (int, float))
            or not math.isfinite(credits) or credits < 0):
        raise ValueError("BounceBan returned no valid verification-credit balance")
    return {"value": credits, "unit": "verification credits", "note": ""}


async def _dropcontact(c, key):
    response = await c.post(
        "https://api.dropcontact.com/v1/enrich/all",
        headers={"X-Access-Token": key}, json={"data": [{}]},
    )
    response.raise_for_status()
    data = response.json()
    credits = data.get("credits_left") if isinstance(data, dict) and not data.get("error") else None
    if (isinstance(credits, bool) or not isinstance(credits, (int, float))
            or not math.isfinite(credits) or credits < 0):
        raise ValueError("Dropcontact returned no valid credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _zerobounce(c, key):
    # Free balance route. ZeroBounce returns the balance as either a JSON number or a decimal
    # string. A bad key can still answer HTTP 200 with the documented -1 sentinel.
    try:
        d = await _get(c, "https://api.zerobounce.net/v2/getcredits",
                       params={"api_key": key})
    except httpx.HTTPError as exc:
        # HTTP errors may include the request URL and its private query key.
        raise ValueError(f"ZeroBounce balance request failed ({type(exc).__name__})") from None
    raw = d.get("Credits") if isinstance(d, dict) else None
    if type(raw) is int:
        credits = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        credits = int(raw.strip())
    else:
        raise ValueError("ZeroBounce returned no valid credit balance") from None
    if credits < 0:
        raise ValueError("ZeroBounce rejected the balance request")
    return {"value": credits, "unit": "credits",
            "note": "PAYG balance; treg treats replenishment as manual"}


async def _datagma(c, key):
    """Read only the spendable balance from Datagma's private account response."""
    try:
        d = await _get(c, "https://gateway.datagma.net/api/ingress/v1/mine",
                       params={"apiId": key})
    except httpx.HTTPError as exc:
        # HTTP errors may include the request URL and its private query credential.
        raise ValueError(f"Datagma balance request failed ({type(exc).__name__})") from None
    raw = d.get("currentCredit") if isinstance(d, dict) else None
    try:
        credits = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Datagma returned no valid credit balance") from None
    if isinstance(raw, bool) or not math.isfinite(credits) or credits < 0:
        raise ValueError("Datagma returned no valid credit balance")
    value = int(credits) if credits.is_integer() else credits
    return {"value": value, "unit": "credits", "note": "Prepaid balance; replenished manually"}


async def _leadmagic(c, key):
    r = await c.post("https://api.leadmagic.io/v1/credits", headers={"X-API-Key": key})
    r.raise_for_status()
    d = r.json()
    return {"value": d.get("credits"), "unit": "credits",
            "note": "FROZEN" if d.get("is_frozen") else ""}


async def _lusha(c, key):
    d = await _get(c, "https://api.lusha.com/v3/account/usage", headers={"api_key": key})
    cr = d.get("credits", {})
    return {"value": cr.get("remaining"), "unit": "credits",
            "note": f"{cr.get('used')}/{cr.get('total')} used"}


async def _diffbot(c, key):
    # The account API lives on api.diffbot.com, not the kg.diffbot.com the catalog routes use.
    d = await _get(c, "https://api.diffbot.com/v4/account", params={"token": key})
    used = sum(day.get("credits", 0) for day in d.get("usage", []))
    plan = d.get("planCredits")
    return {"value": (plan - used) if isinstance(plan, (int, float)) else None,
            "unit": "credits left", "note": f"plan {plan}, {used} used since {d.get('planStart')}"}


async def _apify(c, key):
    d = await _get(c, "https://api.apify.com/v2/users/me/limits",
                   headers={"Authorization": f"Bearer {key}"})
    data = d.get("data", {})
    used = (data.get("current") or {}).get("monthlyUsageUsd", data.get("monthlyUsageUsd"))
    cap = (data.get("limits") or {}).get("maxMonthlyUsageUsd")
    val = (cap - used) if isinstance(cap, (int, float)) and isinstance(used, (int, float)) else None
    return {"value": val, "unit": "USD left this cycle",
            "note": f"${used:.2f} of ${cap} cap used" if isinstance(used, (int, float)) else ""}


async def _serpstat(c, key):
    # JSON-RPC over POST with the token as a query param; the no-"Api"-infix method spelling is the
    # one that works live — see the discrepancy note in src/treg/catalog/serpstat.yaml.
    r = await c.post(f"https://api.serpstat.com/v4/?token={key}",
                     json={"id": "1", "method": "SerpstatLimitsProcedure.getStats", "params": {}})
    r.raise_for_status()
    data = (r.json().get("result") or {}).get("data", {})
    return {"value": data.get("left_lines"), "unit": "API lines left",
            "note": f"{data.get('used_lines')}/{data.get('max_lines')} used"}


async def _thecompaniesapi(c, key):
    # Two hops: the user object names the team, the team object carries the credits.
    h = {"Authorization": f"Basic {key}"}
    user = await _get(c, "https://api.thecompaniesapi.com/v2/user", headers=h)
    team = await _get(c, f"https://api.thecompaniesapi.com/v2/teams/{user['currentTeamId']}",
                      headers=h)
    return {"value": team.get("credits"), "unit": "credits", "note": ""}


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


async def _apollo(c, key):
    # api_profile with include_credit_usage meters each pool. The one that runs out is the LEAD
    # pool (Apollo's 422 names `credit_type: lead credits`, `credit_balance: 0`), which every enrich
    # match and search page draws on, and `num_credits_remaining` counts it down.
    # `total_unified_credits_used` moves with `num_direct_dial_credits_used` (phone reveals) only:
    # the granted pool minus it stays high while Apollo refuses every enrich. The legacy field has
    # read a stale 0 on a healthy account before; that costs a minute of refusals per sweep (a
    # probe's 2xx lifts the reading), where a stale high reading relays every call into the 422.
    # Without the lead field there is no reading (stale): the unified meter is no stand-in for it.
    d = await _get(c, "https://api.apollo.io/api/v1/users/api_profile",
                   params={"include_credit_usage": "true"}, headers={"X-Api-Key": key})
    lead = d.get("num_credits_remaining")
    left = lead if _number(lead) else None
    dial, dial_used = d.get("effective_num_direct_dial_credits"), d.get("num_direct_dial_credits_used")
    dial_left = dial - dial_used if _number(dial) and _number(dial_used) else dial
    return {"value": left, "unit": "credits",
            "note": f"lead pool {d.get('effective_num_lead_credits')} granted, direct-dial {dial_left} left, "
                    f"ai {d.get('effective_num_ai_credits')}"}


async def _companyenrich(c, key):
    d = await _get(c, "https://api.companyenrich.com/v2/me",
                   headers={"Authorization": f"Bearer {key}"})
    cr = d.get("credits", {})
    used, total = cr.get("used"), cr.get("total")
    left = (total - used) if isinstance(total, (int, float)) and isinstance(used, (int, float)) else None
    return {"value": left, "unit": "credits left", "note": f"{used}/{total} used"}


async def _oceanio(c, key):
    d = await _get(c, "https://api.ocean.io/v2/credits/balance", headers={"X-Api-Token": key})
    cr = d.get("credits", {})
    one, rec = cr.get("oneTime", 0) or 0, cr.get("recurrent", 0) or 0
    return {"value": one + rec, "unit": "credits",
            "note": f"{one:g} one-time + {rec:g} recurring, "
                    f"{d.get('dailyLimitRateLeft')} daily-rate calls left"}


async def _tomba(c, key, cred):
    # Tomba's meaningful routes need the key AND the secret header; the secret rides its own
    # platform slot (TOMBA.platform_extra_setting) rather than being packed into one value.
    secret = cred("platform_key_tomba_secret")
    d = await _get(c, "https://api.tomba.io/v1/me",
                   headers={"X-Tomba-Key": key, "X-Tomba-Secret": secret})
    d = d.get("data", d)
    req = d.get("requests", {})
    dom, ver = req.get("domains", {}), req.get("verifications", {})
    return {"value": (dom.get("available", 0) - dom.get("used", 0)), "unit": "searches left",
            "note": f"verifications {ver.get('available', 0) - ver.get('used', 0)} left, "
                    f"plan {((d.get('pricing') or {}).get('name', '?'))}"}


async def _hlrlookup(c, key, cred):
    # Free. Both halves of the pair ride in the JSON body; the secret has its own platform slot
    # (HLRLOOKUP.platform_extra_setting). Credits can be fractional (cache hits cost half a credit).
    secret = cred("platform_key_hlrlookup_secret")
    r = await c.post("https://api.hlrlookup.com/apiv2/balance",
                     json={"api_key": key, "api_secret": secret})
    r.raise_for_status()
    d = r.json()
    raw = d.get("Credits") if isinstance(d, dict) and d.get("Status") == "OK" else None
    try:
        balance = Decimal(str(raw)) if not isinstance(raw, bool) and raw is not None else None
    except (InvalidOperation, ValueError):
        balance = None
    if balance is None or not balance.is_finite():
        raise ValueError("HLR Lookup balance returned an invalid credit count")
    return {"value": float(balance), "unit": "credits", "note": ""}


async def _forager(c, key):
    # Free: GET /api/users/current/ spends nothing, needs no account id in the path and answers 403
    # for a bad key. The key's one account carries the plan's credit balance.
    d = await _get(c, "https://api-v2.forager.ai/api/users/current/", headers={"X-API-KEY": key})
    accounts = d.get("accounts") if isinstance(d, dict) else None
    sub = (accounts[0] or {}).get("subscription") if isinstance(accounts, list) and accounts else None
    try:
        balance = Decimal(str(sub.get("credits_balance"))) if isinstance(sub, dict) else None
    except (InvalidOperation, ValueError):
        balance = None
    if balance is None or not balance.is_finite():
        raise ValueError("Forager returned no credit balance")
    tier = (sub.get("subscription_tier") or {}).get("name", "?")
    return {"value": float(balance), "unit": "credits",
            "note": f"plan {tier}, subscription {'active' if sub.get('is_active') else 'inactive'}"}


async def _predictleads(c, key):
    # The platform slot holds base64("api_key:api_token") for HTTP Basic — pass it straight through.
    d = await _get(c, "https://predictleads.com/api/v3/api_subscription",
                   headers={"Authorization": f"Basic {key}"})
    attrs = ((d.get("data") or [{}])[0]).get("attributes", {})
    quota, used = attrs.get("monthly_credits_quota"), attrs.get("monthly_credits_used")
    left = (quota - used) if isinstance(quota, (int, float)) and isinstance(used, (int, float)) else None
    return {"value": left, "unit": "credits left this month",
            "note": f"{used}/{quota} used, subscription {attrs.get('status', '?')}"}


async def _findymail(c, key):
    d = await _get(c, "https://app.findymail.com/api/credits",
                   headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    return {"value": d.get("credits"), "unit": "finder credits",
            "note": f"verifier {d.get('verifier_credits')} left (separate pool)"}


async def _anymailfinder(c, key):
    d = await _get(c, "https://api.anymailfinder.com/v5.1/account",
                   headers={"Authorization": key})
    credits = d.get("credits_left")
    if isinstance(credits, bool) or not isinstance(credits, int) or credits < 0:
        raise ValueError("Anymail Finder account returned an invalid credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _descovo(c, key):
    # Free: GET /v1/credits never charges; the plan's monthly credits reset on resetsOn.
    d = await _get(c, "https://api.descovo.com/v1/credits", headers={"Authorization": f"Bearer {key}"})
    data = d.get("data") if isinstance(d, dict) else None
    credits = _finite(data.get("available")) if isinstance(data, dict) else None
    if credits is None:
        raise ValueError("Descovo returned no credit balance")
    return {"value": credits, "unit": "credits", "note": f"resets {data.get('resetsOn') or '?'}"}


async def _getxapi(c, key):
    # Free: GET /account/me never charges. Calls spend the plan credits first, then the PAYG ones.
    d = await _get(c, "https://api.getxapi.com/account/me", headers={"Authorization": f"Bearer {key}"})
    total = _finite(d.get("balance_total")) if isinstance(d, dict) else None
    if total is None:
        raise ValueError("GetXAPI returned no credit balance")
    return {"value": total, "unit": "credits",
            "note": f"plan {d.get('plan_credits_remaining')} (expires {d.get('plan_credits_expires_at') or '?'}), "
                    f"pay-as-you-go {d.get('credits_remaining')}"}


async def _surfe(c, key):
    # Free. Mobile, email and search credits are separate pools; the phone finder spends mobile.
    d = await _get(c, "https://api.surfe.com/v1/credits", headers={"Authorization": f"Bearer {key}"})
    raw = d.get("totalMobile") if isinstance(d, dict) else None
    credits = _finite(raw)
    if credits is None:
        raise ValueError("Surfe returned no mobile credit balance")
    return {"value": credits, "unit": "credits", "note": "mobile credits"}


async def _upcell(c, key):
    # Free: POST /v1/enrich/usageStats never charges. creditBalance is a decimal string, and it
    # moves some time after a call, not with it.
    r = await c.post("https://app.upcell.io/v1/enrich/usageStats", headers={"Authorization": key},
                     json={"start_date": "2026-01-01"})
    r.raise_for_status()
    d = r.json()
    raw = d.get("creditBalance") if isinstance(d, dict) else None
    try:
        credits = _finite(float(raw)) if isinstance(raw, str) else _finite(raw)
    except ValueError:
        credits = None
    if credits is None:
        raise ValueError("Upcell returned no credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _millionphones(c, key):
    # Free: GET /v1/credits never charges and reports what is left to spend now.
    d = await _get(c, "https://millionphones.com/v1/credits", headers={"x-api-key": key})
    credits = _finite(d.get("remaining")) if isinstance(d, dict) else None
    if credits is None:
        raise ValueError("MillionPhones returned no credit balance")
    return {"value": credits, "unit": "credits", "note": f"plan {d.get('plan') or '?'}"}


async def _enrow(c, key):
    d = await _get(c, "https://api.enrow.io/account/info", headers={"x-api-key": key})
    credits = _finite(d.get("credits")) if isinstance(d, dict) else None
    if credits is None or credits < 0:
        raise ValueError("Enrow account returned an invalid credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _filtrat(c, key):
    d = await _get(c, "https://filtrat.io/v1/credits/balance", headers={"Authorization": f"Bearer {key}"})
    credits = _finite(d.get("balance")) if isinstance(d, dict) else None
    if credits is None or credits < 0:
        raise ValueError("Filtrat returned an invalid credit balance")
    return {"value": credits, "unit": "credits", "note": ""}


async def _branddev(c, key):
    # No free account route exists — but a deliberate no-param call is a FREE validation error
    # (400, credits_consumed 0) whose body still carries key_metadata.credits_remaining.
    r = await c.get("https://api.context.dev/v1/brand/retrieve",
                    headers={"Authorization": f"Bearer {key}"})
    meta = (r.json() or {}).get("key_metadata", {}) if r.status_code < 500 else {}
    return {"value": meta.get("credits_remaining"), "unit": "credits",
            "note": "read from the free validation-error response (no account endpoint exists)"}


async def _leadsforge(c, key):
    d = await _get(c, "https://api.leadsforge.ai/public/v1/balance",
                   headers={"Authorization": f"Bearer {key}"})
    return {"value": d.get("availableCredits"), "unit": "credits",
            "note": f"{d.get('reservedCredits', 0)} reserved; "
                    f"email {d.get('emailEnrichmentPrice')} / phone {d.get('phoneNumberEnrichmentPrice')} credits"}


async def _fiber_ai(c, key):
    # GET /v1/get-org-credits is Fiber's free registry probe (documented in catalog/fiber-ai.yaml);
    # it is not a catalog endpoint. `output` lists one entry per credit pool, and the first can be a
    # spent trial pool while a paid pool still has credits, so the balance is the sum over pools.
    # `usagePeriodResetsOn` sits a century out on the trial pool, so treat `available` as a prepaid
    # balance, not a monthly quota.
    d = await _get(c, "https://api.fiber.ai/v1/get-org-credits", headers={"x-api-key": key})
    pools = [p for p in (d.get("output") or []) if isinstance(p, dict)]
    counts = [p.get("available") for p in pools]
    if not counts or any(type(n) not in (int, float) or not math.isfinite(n) or n < 0 for n in counts):
        raise ValueError("Fiber AI returned no valid credit pools")
    detail = ", ".join(f"{p.get('available')}/{p.get('max')} (resets "
                       f"{(p.get('usagePeriodResetsOn') or '')[:10]})" for p in pools)
    return {"value": sum(counts), "unit": "credits",
            "note": f"{len(pools)} pool(s) available/max: {detail}"}


async def _coingecko(c, key):
    # /key is the Pro API's free usage route (Basic plan and up); the quota is calls per billing month.
    d = await _get(c, "https://pro-api.coingecko.com/api/v3/key", headers={"x-cg-pro-api-key": key})
    return {"value": d.get("current_remaining_monthly_calls"), "unit": "calls left this month",
            "note": f"plan {d.get('plan')}, {d.get('current_total_monthly_calls')}/"
                    f"{d.get('monthly_call_credit')} used, {d.get('rate_limit_request_per_minute')} rpm"}


async def _twelvedata(c, key):
    # Twelve Data meters per MINUTE, not per month: plan_limit is the credits/min cap. The call
    # itself costs 1 credit — trivial, but not zero like the others.
    d = await _get(c, "https://api.twelvedata.com/api_usage", params={"apikey": key})
    used, cap = d.get("current_usage"), d.get("plan_limit")
    left = (cap - used) if isinstance(cap, (int, float)) and isinstance(used, (int, float)) else None
    daily = d.get("daily_usage")
    return {"value": left, "unit": "credits left this minute",
            "note": f"{used}/{cap} per-minute credits used" + (f", {daily} used today" if daily is not None else "")}


async def _influencersclub(c, key):
    # Plural `accounts` + trailing slash is the path that answers; the guides page's
    # /account/credits spelling 404s (probed 2026-08-22). Credits are a carry-over balance.
    d = await _get(c, "https://api-dashboard.influencers.club/public/v1/accounts/credits/",
                   headers={"Authorization": f"Bearer {key}"})
    return {"value": d.get("credits_available"), "unit": "credits",
            "note": f"{d.get('credits_used')} used to date"}


async def _leewou(c, key):
    # Free. A postpaid account reads its credit limit less unpaid usage; a paid invoice frees it.
    d = await _get(c, "https://api.leewou.com/v1/account/credits", headers={"Authorization": f"Bearer {key}"})
    return {"value": _balance(d.get("balance"), "Leewou"), "unit": "credits",
            "note": f"{d.get('reserved')} reserved for running jobs"}


async def _spyfu(c, key):
    # The Account API was missed on the 2026-08-12 sweep; it reports the month's included units
    # (rows) against usage, plus the overage cost in USD. Month is UTC. Units past the allowance are
    # billed as overage, not refused, so a spent allowance is informational: reading it as an empty
    # balance would make the sweep refuse calls the account still serves.
    from datetime import datetime, timezone
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    d = await _get(c, f"https://api.spyfu.com/apis/accounts_api/v2/usage/month/{month}",
                   params={"api_key": key})
    base, used = d.get("baseUnits"), d.get("unitsUsed")
    if type(base) not in (int, float) or type(used) not in (int, float):
        raise ValueError("SpyFu returned no valid monthly usage")
    note = (f"{used}/{base} used, {d.get('requestCount')} requests, "
            f"overage ${d.get('finalCost', 0)} ({d.get('serviceLevelName')})")
    row = {"value": base - used, "unit": "units left this month", "note": note}
    if used >= base:
        row |= {"informational": True,
                "note": note + "; informational: allowance spent, further units bill as overage"}
    return row


async def _icypeas(c, key):
    # Raw key in Authorization (no Bearer); an empty body returns the key owner's own record.
    r = await c.post("https://app.icypeas.com/api/a/actions/subscription-information",
                     headers={"Authorization": key}, json={})
    r.raise_for_status()
    d = r.json()
    return {"value": d.get("credits"), "unit": "credits",
            "note": f"status {d.get('status')}, plan {d.get('plan') or '-'}, "
                    f"daily quota {(d.get('quotas') or {}).get('daily')}"}


async def _pdl(c, key):
    # No account route (/v5/account 404s) — but a param-less enrich call is a FREE 400
    # (x-call-credits-spent: 0) that still carries the x-totallimit-* balance headers.
    r = await c.get("https://api.peopledatalabs.com/v5/person/enrich", headers={"X-Api-Key": key})
    h = r.headers
    spent = h.get("x-call-credits-spent")
    if spent not in (None, "0"):
        return {"value": None, "unit": "", "note": f"probe unexpectedly charged {spent} credits"}
    val = h.get("x-totallimit-remaining")
    return {"value": float(val) if val else None, "unit": "credits (enrich meter)",
            "note": f"purchased {h.get('x-totallimit-purchased-remaining')} + overage "
                    f"{h.get('x-totallimit-overages-remaining')}, lifetime used {h.get('x-lifetime-used')}; "
                    "read from the free 400's headers"}


async def _brightdata(c, key):
    # GET /customer/balance returns account balance and pending charges (USD).
    # Requires billing permission on the API token — if the token lacks it, the request
    # returns 403 and the exception path surfaces the permission issue as a note.
    # The response carries balance, credit, prepayment and pending_costs.
    d = await _get(c, "https://api.brightdata.com/customer/balance",
                   headers={"Authorization": f"Bearer {key}"})
    return {"value": d.get("balance"), "unit": "USD",
            "note": f"pending ${d.get('pending_costs', 0):.2f} this cycle"}


async def _crustdata(c, key):
    # GET /account/credits is free (does not consume credits). Requires x-api-version header.
    d = await _get(c, "https://api.crustdata.com/account/credits",
                   headers={"Authorization": f"Bearer {key}", "x-api-version": "2025-11-01"})
    acct = d.get("account", {})
    rec = acct.get("recurring_credits")
    freq = acct.get("recurring_credits_frequency")
    refresh = (acct.get("recurring_credits_refresh_date") or "")[:10]
    note = f"recurring {rec} {freq}, refreshes {refresh}" if rec else "no recurring grant"
    return {"value": acct.get("credits"), "unit": "credits", "note": note}


async def _bloomberry(c, key):
    # The free trend response carries the balance in a header.
    r = await c.get("https://api.revealera.com/vendors/trend.json", params={"vendor_name": "Salesforce CRM"},
                    headers={"Authorization": f"Bearer {key}"})
    r.raise_for_status()
    remaining = r.headers.get("X-Credits-Month-Remaining", "")
    if not remaining.isascii() or not remaining.isdecimal():
        raise ValueError("Bloomberry returned no valid API credit balance")
    return {"value": int(remaining), "unit": "API credits", "note": "Remaining monthly credits"}


async def _theirstack(c, key):
    d = await _get(c, "https://api.theirstack.com/v0/billing/credit-balance",
                   headers={"Authorization": f"Bearer {key}"})
    total = d.get("api_credits") if isinstance(d, dict) else None
    used = d.get("used_api_credits") if isinstance(d, dict) else None
    if type(total) is not int or total < 0 or type(used) is not int or used < 0:
        raise ValueError("TheirStack returned no valid API credit balance")
    return {"value": max(total - used, 0), "unit": "API credits", "note": "Available API credits"}


async def _jobspipe(c, key):
    # GET /v1/account does not count spend from the one-time free grant; the free export estimate
    # answers the spendable balance (and 401 for a bad key).
    r = await c.post("https://api.jobspipe.dev/v1/jobs/export/estimate",
                     headers={"Authorization": f"Bearer {key}"}, json={"job_id_or": ["treg-balance-probe"]})
    r.raise_for_status()
    d = r.json()
    credits = d.get("balance") if isinstance(d, dict) else None
    if type(credits) is not int or credits < 0:
        raise ValueError("JobsPipe returned no valid credit balance")
    return {"value": credits, "unit": "credits", "note": "spendable credits from the free export estimate"}


async def _mapsdata(c, key):
    # GET /usage is MapsData's free registry probe. `scraping_credits` is the spendable balance and
    # null means the account has no credit cap; `can_submit` goes false once it reaches zero.
    d = await _get(c, "https://mapsdata.ai/api/v1/usage", headers={"Authorization": f"Bearer {key}"})
    credits = d.get("scraping_credits") if isinstance(d, dict) else None
    if credits is not None and (type(credits) is not int or credits < 0):
        raise ValueError("MapsData returned no valid credit balance")
    state = "allowed" if d.get("can_submit") is True else "blocked" if d.get("can_submit") is False else "unknown"
    cap = "no credit cap" if credits is None else "spendable Scraping Credits"
    return {"value": credits, "unit": "credits",
            "note": f"{cap}; plan {d.get('plan_tier') or 'unknown'}; submissions {state}"}


async def _enrichlayer(c, key):
    d = await _get(c, "https://enrichlayer.com/api/v2/credit-balance",
                   headers={"Authorization": f"Bearer {key}"})
    balance = d.get("credit_balance") if isinstance(d, dict) else None
    if isinstance(balance, bool) or not isinstance(balance, (int, float)) \
            or not math.isfinite(balance) or balance < 0:
        raise ValueError("Enrichlayer returned no valid credit balance")
    return {"value": balance, "unit": "credits", "note": "pay-as-you-go balance"}


async def _akta(c, key):
    # GET /mcp/account is free — returns plan tier and remaining credit balance.
    # The response carries credit_balance, balance_amount, currency, package_type, is_enterprise and more.
    d = await _get(c, "https://api.akta.pro/api/v1/mcp/account",
                   headers={"x-api-key": key})
    tier = d.get("package_type", "unknown")
    enterprise = " (enterprise)" if d.get("is_enterprise") else ""
    # credit_balance is the prepaid credits; balance_amount is USD if any
    return {"value": d.get("credit_balance"), "unit": "credits",
            "note": f"tier {tier}{enterprise}, lifetime {d.get('lifetime_consumed_credits', 0)} used"}


def _balance(raw, vendor: str, *, signed: bool = False):
    value = _finite(raw)
    if value is None or (value < 0 and not signed):
        raise ValueError(f"{vendor} returned no valid balance")
    return value


async def _openrouter(c, key, cred):
    # GET /api/v1/credits is free but takes a management key; the inference key held in the slot
    # gets 401 there, and GET /api/v1/key reports only that key's own spending cap.
    management = cred("platform_openrouter_management_key").strip()
    if not management:
        return {"value": None, "unit": "", "no_api": True,
                "note": "no OpenRouter management credential configured; account credits are in the dashboard"}
    d = await _get(c, "https://openrouter.ai/api/v1/credits",
                   headers={"Authorization": f"Bearer {management}"})
    data = d.get("data") if isinstance(d, dict) and isinstance(d.get("data"), dict) else {}
    total = _balance(data.get("total_credits"), "OpenRouter")
    used = _balance(data.get("total_usage"), "OpenRouter")
    return {"value": total - used, "unit": "USD", "note": f"{used:g} used of {total:g} purchased"}


async def _anyapi(c, key):
    # GET /v1/balance is documented as free; `usd` is the prepaid wallet (api.getanyapi.com/openapi.json).
    d = await _get(c, "https://api.getanyapi.com/v1/balance", headers={"X-API-Key": key})
    return {"value": _balance(d.get("usd"), "AnyAPI"), "unit": "USD", "note": "prepaid wallet"}


async def _unlimitedscrapers(c, key):
    # GET /v1/usage is free and works at a zero balance; data.balance_usd is the prepaid wallet.
    d = await _get(c, "https://api.unlimitedscrapers.com/v1/usage", params={"days": 1},
                   headers={"x-api-key": key})
    body = d.get("data") if isinstance(d, dict) and isinstance(d.get("data"), dict) else {}
    return {"value": _balance(body.get("balance_usd"), "Unlimited Scrapers"), "unit": "USD",
            "note": "prepaid wallet"}


async def _vaquill(c, key):
    d = await _get(c, "https://api.vaquill.ai/api/v1/credits/balance", headers={"Authorization": f"Bearer {key}"})
    return {"value": _balance(d.get("creditsRemaining"), "Vaquill"), "unit": "credits",
            "note": "Available credits"}


async def _queryingai(c, key):
    d = await _get(c, "https://api.querying.ai/v1/credits", headers={"Authorization": f"Bearer {key}"})
    if d.get("success") is not True or "postpaid" not in d:
        raise ValueError("Querying.ai returned no credit terms")
    plan = d["postpaid"]
    if plan is not None:
        if not isinstance(plan, dict) or "monthlyLimit" not in plan:
            raise ValueError("Querying.ai returned no monthly limit")
        if plan["monthlyLimit"] is None:
            return {"value": None, "unit": "credits", "informational": True,
                    "note": "Uncapped monthly usage"}
    return {"value": _balance(d.get("remaining"), "Querying.ai"), "unit": "credits",
            "note": "Remaining monthly allowance" if plan is not None else "Available credits"}


async def _cloro(c, key):
    # GET /v1/credits charges 0 credits (cloro.com/docs/api-reference/endpoint/get-credits).
    d = await _get(c, "https://api.cloro.dev/v1/credits", headers={"Authorization": f"Bearer {key}"})
    return {"value": _balance(d.get("remaining"), "cloro", signed=True), "unit": "credits",
            "note": f"{d.get('perCycle')} per cycle; cycle resets {(d.get('cycleResetsAt') or '?')[:10]}"}


async def _crawl4ai(c, key):
    d = await _get(c, "https://api.crawl4ai.com/v1/billing/balance", headers={"Authorization": f"Bearer {key}"})
    mc = d.get("credit_mc")
    return {"value": _balance(mc / 1000 if type(mc) in (int, float) else None, "Crawl4AI"), "unit": "credits",
            "note": f"plan {d.get('tier')}"}


async def _reapi(c, key):
    # GET /api/v1/balance does not consume credits; 1 credit = $0.001 (reapi.ai/docs/api/balance).
    d = await _get(c, "https://reapi.ai/api/v1/balance", headers={"Authorization": f"Bearer {key}"})
    return {"value": _balance(d.get("balance"), "reAPI"), "unit": "credits",
            "note": "1 credit = $0.001"}


async def _piapi(c, key):
    # GET /account/info names `equivalent_in_usd` as the valid balance (piapi.ai/docs/account-info-api)
    # but publishes no response schema, so accept it top-level or under `data` and fail otherwise.
    d = await _get(c, "https://api.piapi.ai/account/info", headers={"x-api-key": key})
    body = d.get("data") if isinstance(d.get("data"), dict) else d
    return {"value": _balance(body.get("equivalent_in_usd"), "PiAPI"), "unit": "USD",
            "note": "equivalent_in_usd from account info"}


BALANCE_ROUTES = {
    "everyinfra": _everyinfra,
    "orbisearch": _orbisearch,
    "airscale": _airscale,
    "scrappa": _scrappa,
    "dropcontact": _dropcontact,
    "bloomberry": _bloomberry,
    "theirstack": _theirstack,
    "jobspipe": _jobspipe,
    "mapsdata": _mapsdata,
    "anyapi": _anyapi,
    "unlimitedscrapers": _unlimitedscrapers,
    "cloro": _cloro,
    "vaquill": _vaquill,
    "queryingai": _queryingai,
    "openrouter": _openrouter,
    "crawl4ai": _crawl4ai,
    "piapi": _piapi,
    "reapi": _reapi,
    "enrichlayer": _enrichlayer,
    "akta": _akta,
    "brightdata": _brightdata,
    "crustdata": _crustdata,
    "dropleads": _dropleads,
    "fiber_ai": _fiber_ai,
    "spyfu": _spyfu,
    "icypeas": _icypeas,
    "pdl": _pdl,
    "coingecko": _coingecko,
    "twelvedata": _twelvedata,
    "influencersclub": _influencersclub,
    "leewou": _leewou,
    "apollo": _apollo,
    "branddev": _branddev,
    "companyenrich": _companyenrich,
    "findymail": _findymail,
    "anymailfinder": _anymailfinder,
    "enrow": _enrow,
    "filtrat": _filtrat,
    "filtrat_finder": _filtrat,
    "leadsforge": _leadsforge,
    "oceanio": _oceanio,
    "predictleads": _predictleads,
    "tomba": _tomba,
    "hlrlookup": _hlrlookup,
    "forager": _forager,
    "millionphones": _millionphones,
    "descovo": _descovo,
    "getxapi": _getxapi,
    "upcell": _upcell,
    "surfe": _surfe,
    "dataforseo": _dataforseo,
    "tikhub": _tikhub,
    "tinyfish": _tinyfish,
    "agentline": _agentline,
    "computesdk": _computesdk,
    "fishaudio": _fishaudio,
    "tavily": _tavily,
    "search1api": _search1api,
    "linkup": _linkup,
    "you": _you,
    "serper": _serper,
    "searchapi": _searchapi,
    "litescrape": _litescrape,
    "olostep": _olostep,
    "firecrawl": _firecrawl,
    "spidercloud": _spidercloud,
    "scrapegraphai": _scrapegraphai,
    "scrapecreators": _scrapecreators,
    "virloai": _virloai,
    "tastelabs": _tastelabs,
    "serpapi": _serpapi,
    "moz": _moz,
    "seranking": _seranking,
    "hunter": _hunter,
    "harvestapi": _harvestapi,
    "fetchinio": _fetchinio,
    "sixtyfour": _sixtyfour,
    "leadocean": _leadocean,
    "blitzapi": _blitzapi,
    "mobiusengine_jobs": _mobiusengine_jobs,
    "hirebase": _hirebase,
    "prospeo": _prospeo,
    "aiark": _aiark,
    "wiza": _wiza,
    "getleadsio": _getleadsio,
    "sumble": _sumble,
    "moltsets": _moltsets,
    "openmart": _openmart,
    "fundable": _fundable,
    "trykitt": _trykitt,
    "contactout": _contactout,
    "millionverifier": _millionverifier,
    "bounceban": _bounceban,
    "zerobounce": _zerobounce,
    "datagma": _datagma,
    "leadmagic": _leadmagic,
    "lusha": _lusha,
    "diffbot": _diffbot,
    "apify": _apify,
    "serpstat": _serpstat,
    "thecompaniesapi": _thecompaniesapi,
}

# Verified to publish NO free standalone balance/credits API. Some are dashboard-only; Scrubby
# exposes remaining credits only on verification responses, which the collector must not spend to
# obtain. Kept explicit so the report names them instead of silently skipping, and so a future probe
# has a list of what to re-check.
NO_BALANCE_API = {
    "corpoapi": "GET /v1/usage returns usage totals; the published docs name no remaining-balance "
                "field; the prepaid USD balance is visible in the Corpo API dashboard",
    "bravesearch": "no API-key-readable balance or usage endpoint in Brave's Search API; prepaid credits and usage are visible in its dashboard",
    "localfalcon": "no API-key-readable On-Demand usage or balance endpoint; /v2/account does not change with On-Demand spend, which is billed on the monthly invoice",
    "firmable": "partner account billed per call on a monthly invoice; no balance to run out and no balance endpoint",
    "quickenrich": "no balance endpoint, and no response carries the allowance any more: a free "
                   "Contact Finder miss or hit and a billed employee search all return a meta without "
                   "remaining_credits (or no meta), despite the published docs; the subscription "
                   "allowance is visible in the QuickEnrich dashboard only",
    "octen": "no account balance or usage endpoint in the published OpenAPI; "
             "PAYG USD balance and usage are visible in the provider dashboard",
    "parallel": "GET /account/service/v1/balance needs an Account API OAuth access token, "
                "not an API key; the USD balance is visible in the Parallel Platform",
    "valyu": "no documented API endpoint for remaining credits or account usage; "
             "the subscription balance is visible in Valyu's dashboard",
    "perplexity": "no API credit-balance endpoint in the published API reference; "
                  "the prepaid USD balance is visible in the Perplexity API console",
    "datalegion": "no balance endpoint (checked www.datalegion.ai/docs 2026-12-10); the "
                  "Credits-Remaining header rides on paid answers only, one product's key each; "
                  "dashboard only",
    "typesafe": "no balance or usage endpoint in the published OpenAPI (checked api.typesafe.ai/openapi.json 2026-12-10); "
                "the prepaid USD balance is visible in the TypeSafe console",
    "adyntel": "no public balance or usage endpoint in the official API reference "
                "(checked docs.adyntel.com 2026-09-22) — PAYG credits are visible in the "
                "provider dashboard only",
    "aviato": "no public balance endpoint documented (checked docs.data.aviato.co 2026-08-31) — "
              "internal playbooks reference aviato_get_balance but it is not in the public API; "
              "dashboard only",
    "coresignal": "no dedicated balance endpoint (checked docs.coresignal.com 2026-08-31) — "
                  "x-credits-remaining header rides only on BILLED 200s (a free 422 has none); "
                  "dashboard only",
    "exa": "no balance endpoint (checked exa.ai/docs 2026-08-31) — GET /team-management/api-keys/{id}/usage "
           "returns historical costs, not remaining balance; dashboard only",
    "finnhub": "no account/usage endpoint and no rate-limit headers (checked 2026-08-31) — "
               "per-minute limits only, nothing to read back",
    "financialdatasets": "no free balance or usage endpoint in the official API "
                         "(checked www.financialdatasets.ai/openapi.json 2026-09-15) — "
                         "prepaid Credits are visible in the vendor dashboard only",
    "justoneapi": "balance available only via MCP server (get_account_balance tool), no public REST "
                  "endpoint documented (checked docs.justoneapi.com 2026-08-31) — dashboard only",
    "google_ai": "no balance endpoint: the Gemini API bills the key's Google Cloud project "
                 "postpaid, and Cloud Billing reads need OAuth, not the API key (checked "
                 "ai.google.dev 2026-09-29) — spend and budgets live in the Cloud console",
    "theswarm": "no remaining-balance endpoint (checked docs.theswarm.com 2026-12-27); GET /credits/usage "
                "returns credits used, and the plan bills overage",
    "upspring": "no balance endpoint (checked public-api.upspring.ai/v1/docs 2026-12-06); "
                "x-credits-remaining rides only on charged answers, and treg's plan bills overage "
                "at month end",
    "keenable": "no public REST balance or usage endpoint in the official OpenAPI document "
                "(checked docs.keenable.ai 2026-09-23) — the console shows remaining credits and "
                "authenticated MCP calls report only per-call usage",
    "limadata": "no free standalone balance or usage endpoint in the official Basic v2 API "
                "(checked api.limadata.com/docs/basic_v2 2026-09-17) — dashboard only",
    "trestleiq": "no public balance or usage endpoint in the official API reference "
                  "(checked docs.trestleiq.com 2026-09-21) — Developer Portal only",
    "marketstack": "no usage endpoint (checked 2026-08-31) — monthly quota in the dashboard, "
                   "email alerts at 75/90/100%",
    "scrubby": "no free standalone balance or usage endpoint in the official API "
               "(checked docs.scrubby.io 2026-09-16) — remaining_credits appears only on "
               "verification responses; do not spend a verification merely to collect capacity",
    "minimax": "no balance or quota endpoint in the international API reference (checked "
               "platform.minimax.io/docs 2026-10-01) — usage is on the console page only",
    "replicate": "no balance, credit or billing endpoint; GET /v1/account returns identity only "
                 "(checked replicate.com/docs/reference/http 2026-10-01) — dashboard only",
    "tiingo": "no usage API (api/account/usage 404s, checked 2026-08-31) — tiingo.com/account/usage is "
              "a logged-in HTML page only",
}

# platform_key_* slots that are the SECOND half of a provider's credential pair, not a provider of
# their own (see OAuthProvider.platform_extra_setting) — they must not become report rows.
AUX_SLOTS = {"tomba_secret", "hlrlookup_secret", "forager_account"}

# Vendors that keep answering calls past a zero balance and bill the overage. A reading below
# `EMPTY_BELOW` from one of them is `_overdrawn`, never exact: exact, it would refuse calls the
# account still serves. Each needs a balance or quota signature for its eventual refusal
# (`test_every_overdraft_vendor_has_a_refusal_signature`). Every other collector's negative is exact.
OVERDRAFT_SERVED = frozenset({"cloro", "firecrawl", "hlrlookup", "upcell"})

_READS_PAIRED_SETTING = frozenset({"fishaudio", "tomba", "hlrlookup", "openrouter"})


def all_platform_providers() -> list[str]:
    """Every provider with a platform-key slot in Settings — the population a sweep is about."""
    return sorted(name.removeprefix("platform_key_")
                  for name in type(get_settings()).model_fields
                  if name.startswith("platform_key_")
                  and name.removeprefix("platform_key_") not in AUX_SLOTS)


def account_key(provider: str, label: str | None) -> str:
    """How capacity names one of treg's accounts: the provider for the primary, `<provider>#<label>`
    for a further one (`TREG_PLATFORM_ACCOUNTS`)."""
    return f"{provider}#{label}" if label else provider


def split_account(account: str) -> tuple[str, str | None]:
    provider, _, label = account.partition("#")
    return provider, label or None


def extra_accounts() -> list[str]:
    """Every further account, keyed by its provider's Settings slot (`fiber_ai#b`)."""
    return sorted(account_key(platform_setting_name(provider).removeprefix("platform_key_"), slot.slot)
                  for provider, slots in get_settings().platform_extra_accounts().items()
                  for slot in slots)


def account_credential(account: str) -> Callable[[str], str]:
    """`setting -> value` on this account alone: a further account never borrows the primary's half."""
    provider, label = split_account(account)
    settings = get_settings()
    if label is None:
        return lambda setting: getattr(settings, setting, "") or ""
    wanted = platform_setting_name(provider)
    values = next((slot.values for name, slots in settings.platform_extra_accounts().items()
                   if platform_setting_name(name) == wanted for slot in slots if slot.slot == label), {})
    return lambda setting: values.get(setting, "")


def credential_values(provider: str) -> tuple[str, ...]:
    """Every value of treg's credential for `provider`, the second half of a pair included."""
    setting = platform_setting_name(split_account(provider)[0])
    settings = get_settings()
    aux = setting + "_secret"
    pair = settings.platform_credential_values(aux) if aux.removeprefix("platform_key_") in AUX_SLOTS else ()
    return settings.platform_credential_values(setting) + pair


def _failure_note(provider: str, exc: Exception) -> str:
    # httpx exception text carries the request URL, and several balance routes take the key in the query.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__}: {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError | httpx.InvalidURL):
        return type(exc).__name__
    text = f"{type(exc).__name__}: {exc}"
    for value in credential_values(provider):
        text = text.replace(value, "***")
    return text


async def provider_balance(provider: str, client: httpx.AsyncClient | None = None) -> dict:
    """Ask one provider what it thinks our account has left. Never raises — a failure is a row.
    `provider` may name a further account (`apollo#b`): it is read with that account's credentials.

    Reads the SETTING, not `platform_key_for`: the tier-4 allow-list is a serving kill switch, and a
    provider we just switched off is exactly one whose final balance we still want to see."""
    base, label = split_account(provider)
    setting = platform_setting_name(base)
    cred = account_credential(provider)
    key = cred(setting)
    if not key:
        where = f"account {label} in TREG_PLATFORM_ACCOUNTS" if label else f"TREG_{setting.upper()} in the env"
        return {"provider": provider, "value": None, "unit": "", "no_key": True, "note": f"no {where}"}
    if base in NO_BALANCE_API:
        # `no_api` is the machine-readable half of the note: a provider that publishes no meter
        # must not read as a broken key.
        return {"provider": provider, "value": None, "unit": "", "no_api": True,
                "note": NO_BALANCE_API[base]}
    fetch = BALANCE_ROUTES.get(base)
    if fetch is None:
        return {"provider": provider, "value": None, "unit": "", "no_api": True,
                "note": "no fetcher written yet"}
    args = (key, cred) if base in _READS_PAIRED_SETTING else (key,)
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=30, headers={"User-Agent": TREG_USER_AGENT}) as c:
                row = await fetch(c, *args)
        else:
            row = await fetch(client, *args)
    except Exception as exc:  # noqa: BLE001 — a sweep must report, not crash
        return {"provider": provider, "value": None, "unit": "",
                "note": _failure_note(provider, exc)}
    from .policy import EMPTY_BELOW  # policy imports this module
    value = row.get("value")
    if base in OVERDRAFT_SERVED and isinstance(value, (int, float)) and value < EMPTY_BELOW:
        row = _overdrawn(row)
    return {"provider": provider, **row}
