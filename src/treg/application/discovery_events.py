"""The discovery events, `catalog_search_called` and `catalog_get_called`: one property set for
every surface that searches or gets (MCP and the CLI's routes).

An episode is a search, the gets after it and the call it led to. Search, get and `tool_called`
name their caller with the same join properties, `team`, `mcp_caller` and `session`; the contract
is docs/context/architecture/data-model.md ("Episode join").
"""
from __future__ import annotations

import secrets
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import analytics, jsontext
from ..config import get_settings
from ..domain.catalog import store as catalog_store
from ..infra import call_event_quota
from . import daily_free, output_experiments
from .caller_keys import caller_key

if TYPE_CHECKING:
    from .catalog_find import Found

SEARCH_EVENT = "catalog_search_called"
GET_EVENT = "catalog_get_called"
SHOWN_MAX = 25
# No person profile per bearer: the distinct id is a token hash, and an OAuth token rotates.
_PERSONLESS = {"$process_person_profile": False, "$geoip_disable": True}


def new_search_id() -> str:
    return secrets.token_hex(8)


def auth_kind(token: str, *, oauth: bool = False) -> tuple[str, str | None]:
    """How the caller authenticated, and the team an identity token pins (None when it pins none)."""
    from ..domain.identity import session

    if not token:
        return "anonymous", None
    if oauth:
        return "oauth", None
    if (identity := session.read_identity_claims(token)) is not None:
        return "identity", identity.get("org")
    return "token", None


@dataclass(frozen=True)
class Asker:
    """Who searched or got. `team`, `mcp_caller` and `session` join an episode; `arms` are the
    caller's output experiment arms, the ones its answer was shaped in."""
    source: str
    auth_kind: str
    team: str | None = None
    mcp_caller: str | None = None
    session: str | None = None
    mcp_client: str | None = None
    mcp_user_agent: str | None = None
    arms: output_experiments.Arms = field(kw_only=True)

    def properties(self) -> dict[str, Any]:
        arms = self.arms
        if self.source != "mcp":
            arms = {name: arm for name, arm in arms.items()
                    if name not in ("mcp_get_siblings", "mcp_media_lift")}
        return {"source": self.source, "auth_kind": self.auth_kind, "team": self.team or None,
                "mcp_caller": self.mcp_caller or None, "session": (self.session or "")[:64] or None,
                "mcp_client": self.mcp_client, "mcp_user_agent": self.mcp_user_agent,
                **output_experiments.properties(arms)}


@dataclass(frozen=True)
class Shown:
    """One row of a search page as the caller saw it."""
    endpoint_id: str
    job: str | None = None
    kind: str | None = None
    offer: dict | None = None


def capture(event: str, token: str, asker: Asker, properties: dict[str, Any]) -> None:
    props = {**_PERSONLESS, **asker.properties(), **properties}
    analytics.capture(caller_key(token) or "anonymous", event, props)
    if event == SEARCH_EVENT:
        call_event_quota.searched(props)


def _bytes(body: Any) -> int | None:
    if body is None:
        return None
    return len(jsontext.dumps_bytes(body, separators=(",", ":"), default=str))


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def judge_scores(found: Found | None) -> dict[str, Any]:
    """The judge's readings behind a v2 answer, as the event's properties; empty when no judge
    answered. Each score is the value the verdict compared with its threshold."""
    if found is None or found.judgement.probs is None:
        return {}
    platform = found.platform or {}
    scores = {
        "judge_top_fit": max((p for p in found.judgement.probs if p is not None), default=None),
        "judge_kept": len(found.kept),
        "judge_name_p": found.name_p,
        "judge_platform": platform.get("choice"),
        "judge_platform_conf": platform.get("confidence"),
    }
    return {name: value for name, value in scores.items() if value is not None}


def search_properties(
    *, outcome: str, search_id: str | None, rows: list[Shown], body: Any, started: float, query: str,
    total_matches: int | None, verdict: str | None = None, sort: str | None = None,
    added_within_days: int | None = None, free_only: bool = False, access_status: str | None = None,
    connected_shown: int | None = None, daily_free_template_shown: int | None = None,
    daily_free_unsupported: bool = False, judge_ms: int | None = None, judge_error: str | None = None,
    baseline_empty: bool | None = None, found: Found | None = None, suggested: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """`catalog_search_called`'s properties for a page of `rows`, in the order shown."""
    jobs: list[str] = []
    for row in rows:
        if row.job and row.job not in jobs:
            jobs.append(row.job)
    marked = [row for row in rows if row.offer is not None]
    first = rows[0] if rows else None
    listed = not get_settings().hub_limited   # a hub tool's id is public only while the hub is not limited
    return {
        "outcome": outcome,
        "search_id": search_id or new_search_id(),
        "verdict": verdict,
        "sort": sort,
        "added_within_days": added_within_days,
        "query_empty": not (query or "").strip(),
        "shown": len(rows),
        "shown_endpoint_ids": [row.endpoint_id for row in rows if row.kind != "hub" or listed][:SHOWN_MAX],
        "shown_jobs": jobs[:SHOWN_MAX],
        "total_matches": total_matches,
        "routed_shown": sum(row.kind == "routed" for row in rows),
        "connected_shown": connected_shown,
        "free_only": free_only,
        "daily_free_shown": len(marked),
        "daily_free_used_up_shown": sum(daily_free.used_up(row.offer or {}) for row in marked),
        "daily_free_routed_shown": sum(row.kind == "routed" for row in marked),
        "daily_free_template_shown": daily_free_template_shown,
        "daily_free_unsupported": daily_free_unsupported,
        "access_status": access_status,
        **(suggested or {}),
        "skill_shown": ((body or {}).get("skill") or {}).get("id"),
        "top_endpoint_id": first.endpoint_id if first is not None and first.kind != "hub" else None,
        "judge_ms": judge_ms,
        "judge_error": judge_error,
        "baseline_empty": baseline_empty,
        **judge_scores(found),
        "response_bytes": _bytes(body),
        "duration_ms": _elapsed_ms(started),
    }


def get_properties(
    *, outcome: str, status_code: int | None, body: Any, started: float, cat: catalog_store.Catalog,
    raw_ep: dict | None, variant: str | None, call_template_variant: str | None = None,
    requested_limit: int | None = None, routed_providers_truncated: bool | None = None,
    siblings_eligible: bool | None = None,
) -> dict[str, Any]:
    """`catalog_get_called`'s properties for one answer: `body` is what the caller was shown."""
    endpoint_id = capability = provider = kind = None
    hub_listed = has_routed_alternative = None
    if outcome != "unknown" and raw_ep is not None:
        endpoint_id = raw_ep["id"]
        capability = raw_ep.get("capability") or None
        provider = raw_ep.get("provider")
        kind = raw_ep.get("kind")
    elif outcome == "ok" and isinstance(body, dict) and body.get("skill"):
        kind, endpoint_id = "skill", body["skill"]["id"]
    elif outcome == "ok" and isinstance(body, dict):
        ep = body.get("endpoint") or {}
        if ep.get("kind") == "hub":
            kind = provider = "hub"
            hub_listed = bool(ep.get("added")) and not get_settings().hub_limited
            endpoint_id = ep["id"] if hub_listed else None
            if ep.get("capability") in cat.capabilities:
                capability = ep["capability"]
    if kind is not None:
        has_routed_alternative = bool(
            capability and kind != "routed" and catalog_store.routed_parent(cat, capability) is not None)
    answer = body if isinstance(body, dict) else {}
    plan = (answer.get("routing") or {}).get("plan") if outcome == "ok" else None
    if type(requested_limit) is not int or not 1 <= requested_limit <= 1000:
        requested_limit = None
    if outcome != "ok":
        routed_providers_truncated = None
    elif routed_providers_truncated is not None:
        routed_providers_truncated = bool(routed_providers_truncated)
    elif isinstance(plan, list):
        routed_providers_truncated = False
    offer = (answer.get("endpoint") or {}).get("daily_free")
    offer = offer if isinstance(offer, dict) else None
    return {
        "outcome": outcome,
        "status_code": status_code,
        "endpoint_id": endpoint_id,
        "variant": variant,
        "requested_limit": requested_limit,
        "daily_free_offered": offer is not None,
        "daily_free_left": offer.get("left") if offer else None,
        "daily_free_used_up": daily_free.used_up(offer) if offer and offer.get("left") is not None else None,
        "call_template_variant": call_template_variant,
        "capability": capability,
        "provider": provider,
        "kind": kind,
        "hub_listed": hub_listed,
        "has_routed_alternative": has_routed_alternative,
        "siblings_count": len(answer.get("siblings") or []) if outcome == "ok" and body is not None else None,
        "siblings_eligible": siblings_eligible,
        "routing_plan_count": len(plan) if isinstance(plan, list) else None,
        "routed_providers_truncated": routed_providers_truncated,
        "did_you_mean_count": len(answer.get("did_you_mean") or []) if outcome == "unknown" and body is not None else None,
        "response_bytes": _bytes(body),
        "duration_ms": _elapsed_ms(started),
    }


def shown_rows(rows: Iterable[dict], cat: catalog_store.Catalog, *, id_key: str,
               offers: dict[str, dict] | None = None) -> list[Shown]:
    """`Shown` for the rows of an answer, each naming its endpoint under `id_key`. A row marked
    `daily_free` carries its offer from `offers` when given, else the mark itself."""
    out = []
    for row in rows:
        endpoint_id = row.get(id_key)
        if not isinstance(endpoint_id, str):
            continue
        ep = cat.by_id.get(endpoint_id) or {}
        marked = row.get("daily_free")
        offer = None
        if marked:
            offer = offers.get(endpoint_id, {}) if offers is not None else (marked if isinstance(marked, dict) else {})
        out.append(Shown(endpoint_id, ep.get("capability") or row.get("capability") or None,
                         "hub" if row.get("kind") == "hub" else ep.get("kind"), offer))
    return out
