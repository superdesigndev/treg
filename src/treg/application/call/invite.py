"""Which optional hint, if any, rides on a successful call's answer.

Decided once, server-side, after the upstream has answered and before the body streams; every
surface (plain HTTP, CLI, MCP) only translates the resulting `X-Treg-Hint` header.
A review invitation asks the agent for work, so it is rationed twice: `hints.sampled` picks WHICH
calls qualify (deterministic, so `POST /reviews` can recompute eligibility), and a per-team hourly
budget in the shared store caps HOW MANY a team is asked about, whatever its call volume. A team
hammering one endpoint 2,000 times in an hour is asked `review_budget_per_hour` times, not 100.
Once that budget is spent, a call on an endpoint short of reviews (or new to the team) may draw
on a second, smaller one, `review_target_budget_per_hour`.
The feedback hint asks for nothing and stays purely sampled. A custom invitation (a configured
campaign) comes first; its arm is fixed per team, and a control team is recorded, never asked.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Literal

from ... import analytics, hints
from ...client_identity import mcp_host_of
from ...config import HintCampaign, get_settings
from ...hints import (
    LEGACY_KINDS as LEGACY_KINDS,
    UNNAMED_KINDS as UNNAMED_KINDS,
    accepted_kinds as accepted_kinds,
)
from ...infra import kv
from .. import review_targets
from .types import CallContext

Kind = Literal["custom", "review", "mark", "feedback"]
AnswerState = Literal["answered", "empty", "pending"]
BUDGET_WINDOW_S = 3600
DAY_S = 86400
EARLIER_WEEKS = 3
EARLIER_WEEKS_NEEDED = 2
SCHEDULE_DRIFT_MIN = 10


def budget_key(org_id: int) -> str:
    return f"review-budget:{org_id}"


def target_budget_key(org_id: int) -> str:
    return f"review-target-budget:{org_id}"


def mark_budget_key(org_id: int) -> str:
    return f"mark-hint-budget:{org_id}"


def campaign_budget_key(campaign_id: str, org_id: int, capability: str) -> str:
    return f"hint-campaign-budget:{campaign_id}:{org_id}:{capability}"


def campaign_team_budget_key(campaign_id: str, org_id: int) -> str:
    return f"hint-campaign-budget:{campaign_id}:{org_id}"


def campaign_seen_key(campaign_id: str, org_id: int, capability: str) -> str:
    return f"hint-campaign-seen:{campaign_id}:{org_id}:{capability}"


def catalog_endpoint(context: CallContext) -> str | None:
    """The catalog endpoint a call answered for: a direct row's id, or a routed parent's
    (`treg.<capability>`), which runs no marketplace target of its own. None for own tools."""
    if context.marketplace is not None:
        return getattr(context.marketplace, "endpoint_id", None)
    if context.route_summary is not None:
        return context.endpoint_id
    return None


def _markable(endpoint_id: str | None) -> bool:
    capabilities = get_settings().mark_hint_capabilities
    if not endpoint_id:
        return False
    return not capabilities or any(endpoint_id == c or endpoint_id.endswith(f".{c}")
                                   for c in capabilities)


def review_endpoint(context: CallContext) -> str | None:
    """The endpoint a review of this call would be credited to: a direct call's own, or a routed
    one's latest successful child (`credited`), as application.feedback attributes it. Not the
    child whose answer was returned (`served_by`): with X-Treg-Route-Confirm a later provider
    confirms it, and the review goes to that one. None when no child succeeded."""
    if context.marketplace is not None:
        return getattr(context.marketplace, "endpoint_id", None)
    if context.route_summary is not None:
        return context.route_summary.get("credited")
    return None


def reviewable(credential_tier: str | None) -> bool:
    """Calls a review is invited on: direct catalog calls on treg's platform key, and routed
    calls, whose review is credited to the child that answered (application.feedback)."""
    return credential_tier in ("platform", "routed")


def answer_state(context: CallContext, *, empty: bool = False, pending: bool = False) -> AnswerState:
    """Whether the call returned an answer: pending async hold, judged empty/miss, or answered
    (including unjudged calls such as own-key or endpoints without result rules)."""
    if pending:
        return "pending"
    if empty or (context.route_summary or {}).get("hit") is False:
        return "empty"
    return "answered"


async def invitation(context: CallContext, status: int, *, replayed: bool,
                     accepts: frozenset[str] = LEGACY_KINDS,
                     empty: bool = False, pending: bool = False) -> Kind | None:
    """No database, no body access. A kind the client does not show is skipped without spending
    its budget, so the call falls through to one it does; an own tool never qualifies for a
    review even when its name matches an endpoint."""
    if not (200 <= status < 300) or replayed or context.cached:
        return None
    if "custom" in accepts and await _campaign(context, answer_state(context, empty=empty, pending=pending)):
        return "custom"
    marketplace = context.marketplace
    platform = marketplace is not None and getattr(marketplace, "tier", None) == "platform"
    routed = marketplace is None and context.route_summary is not None
    org_id = context.input.caller.org_id
    if ("review" in accepts and (platform or routed)
            and review_targets.sampled(context.call_ref, review_endpoint(context), org_id)):
        settings = get_settings()
        budgets = [(budget_key(org_id), settings.review_budget_per_hour)]
        if (settings.review_target_budget_per_hour > 0
                and review_targets.boosted(review_endpoint(context), org_id)):
            budgets.append((target_budget_key(org_id), settings.review_target_budget_per_hour))
        if len(budgets) == 1:
            used = 0 if await kv.store().take(*budgets[0], BUDGET_WINDOW_S) else None
        else:
            used = await kv.store().take_first(budgets, BUDGET_WINDOW_S)
        if used is not None:
            context.review_budget = ("main", "extra")[used]
            return "review"
    # A mark asks for later work, only once the agent knows; capped per team like a review.
    if ("mark" in accepts and _markable(catalog_endpoint(context))
            and hints.sampled("mark", context.call_ref)):
        if await kv.store().take(mark_budget_key(context.input.caller.org_id),
                                 get_settings().mark_hint_per_hour, BUDGET_WINDOW_S):
            return "mark"
    if "feedback" in accepts and hints.sampled("feedback", context.call_ref):
        return "feedback"
    return None


async def _campaign(context: CallContext, state: AnswerState) -> bool:
    """Whether a campaign asks this call, setting `context.hint_campaign`. Both arms spend the
    window's budget and are recorded as `hint_eligible`, so the two populations match."""
    client = context.input.client
    endpoint_id = catalog_endpoint(context)
    org_id = context.input.caller.org_id
    for campaign in get_settings().hint_campaigns:
        if client.name not in campaign.clients or (campaign.orgs and org_id not in campaign.orgs):
            continue
        host = hints.campaign_host(campaign, client.mcp_client, client.mcp_user_agent)
        capability = hints.campaign_capability(campaign, endpoint_id)
        if host is None or capability is None or hints.campaign_excludes(campaign, client.mcp_user_agent):
            continue
        if campaign.require_answer and state != "answered":
            continue
        facts: dict[str, str] = {}
        repeats: dict[str, int] = {"earlier_days": 0}
        budget = campaign_budget_key(campaign.id, org_id, capability)
        if campaign.trigger == "repeat_capability":
            earlier = await _earlier_days(campaign, org_id, capability)
            if not earlier:
                continue
            last = datetime.fromtimestamp(earlier[-1] * DAY_S, timezone.utc)
            facts = {"days": str(len(earlier)), "last_day": f"{last:%b} {last.day}"}
            repeats = {"earlier_days": len(earlier)}
        elif campaign.trigger == "repeat_weeks":
            weeks = await _earlier_weeks(campaign, org_id, capability)
            if weeks < EARLIER_WEEKS_NEEDED:
                continue
            facts = {"weeks": str(weeks), "work": capability}
            repeats = {"earlier_weeks": weeks}
            budget = campaign_team_budget_key(campaign.id, org_id)
        if not await kv.store().take(budget, 1, campaign.window_days * DAY_S):
            continue
        treated = hints.campaign_treated(campaign, org_id)
        _capture_eligible(context, campaign.id, host, capability, treated, repeats, state)
        if treated:
            context.hint_campaign = (campaign.id, host, capability)
            context.hint_campaign_facts = facts
            return True
    return False


def campaign_words(context: CallContext) -> tuple[int, str, bool]:
    """(variant, text, whether it is written for the person) of the custom invitation `_campaign`
    chose for this call."""
    campaign_id, host, _ = context.hint_campaign
    campaign = next(c for c in get_settings().hint_campaigns if c.id == campaign_id)
    variant, text = hints.campaign_text(campaign, host, context.input.caller.org_id, context.call_ref,
                                        context.hint_campaign_facts)
    return variant, text, campaign.audience == "user"


async def _earlier_days(campaign: HintCampaign, org_id: int, capability: str) -> tuple[int, ...]:
    """The earlier days inside the window on which the team called this capability, oldest first;
    empty on the team's first call of a day it already called on. Each call records today. An
    unread store reads as no earlier day, so a fault asks nobody."""
    store = kv.store()
    key = campaign_seen_key(campaign.id, org_id, capability)
    today = int(time.time() // DAY_S)
    raw = await store.get_text(key) or ""
    days = sorted({int(d) for d in raw.split(",") if d.isdigit() and 0 < today - int(d) <= campaign.window_days})
    if raw.split(",")[-1:] == [str(today)]:
        return ()
    await store.set_text(key, ",".join(map(str, [*days, today])), campaign.window_days * DAY_S)
    return tuple(days)


async def _earlier_weeks(campaign: HintCampaign, org_id: int, work: str) -> int:
    """On how many of the three seven-day spans before this one the team did this work; 0 past the
    first call of a day, and 0 when at least two earlier days, and half of them, started within
    minutes of the same time: a job already on a schedule. An unread store reads as no earlier week."""
    store = kv.store()
    key = campaign_seen_key(campaign.id, org_id, work)
    now = int(time.time())
    today, minute = now // DAY_S, now % DAY_S // 60
    starts = {}
    for start in (await store.get_text(key) or "").split(","):
        day, _, at = start.partition(":")
        if day.isdigit() and at.isdigit() and 0 <= today - int(day) < 7 * (EARLIER_WEEKS + 1):
            starts[int(day)] = int(at)
    if today in starts:
        return 0
    await store.set_text(key, ",".join(f"{d}:{m}" for d, m in [*sorted(starts.items()), (today, minute)]),
                         7 * (EARLIER_WEEKS + 1) * DAY_S)
    drifts = [abs(minute - at) for at in starts.values()]
    if sum(min(d, 1440 - d) <= SCHEDULE_DRIFT_MIN for d in drifts) >= max(2, len(drifts) / 2):
        return 0
    return len({(today - day) // 7 for day in starts} - {0})


def _capture_eligible(context: CallContext, campaign_id: str, host: str, capability: str,
                      treated: bool, repeats: dict[str, int], state: AnswerState) -> None:
    slug = context.input.caller.org.slug
    client = context.input.client
    analytics.capture(analytics.SERVER_DISTINCT_ID, "hint_eligible", {
        "campaign": campaign_id, "arm": "treatment" if treated else "control", "host": host,
        "capability": capability, **repeats, "answer_state": state,
        "call_id": context.call_ref, "client": client.name,
        **mcp_host_of(client), "endpoint_id": catalog_endpoint(context),
    }, groups={"team": slug} if slug else None)
