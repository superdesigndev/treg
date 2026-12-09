"""Treg Wrapped: all-time telemetry aggregation, cited savings math, and sanitized public shares.

Aggregates authoritative all-time spend from `LedgerEntry` (`settle`, `topup`, `grant`) alongside
SQL `GROUP BY` rollups over `CallRecord` and `RunRecord` (never loading raw audit rows into Python).
Public shares are computed strictly server-side from live authenticated data, stripped of PII and
optional spend fields, and stored in `ratestore` under opaque 12-character URL-safe tokens.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import statistics
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import Integer, case, cast, extract, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import oauth_providers, ratestore
from ..domain import money as ledger
from ..domain.catalog import store as catalog_store
from ..models import CallRecord, LedgerEntry, Org, RunRecord
from ..timeutil import utcnow_naive

CACHE_NS = "wrapped_cache"
CACHE_TTL_S = 300

SHARE_NS = "wrapped_share"
SHARE_META_NS = "wrapped_share_meta"
SHARE_WALL_KEY = "meta:wall"
SHARE_DEDUPE_KEY = "meta:wall_dedupe"
_RESERVED_SHARE_KEYS = frozenset({"_wall", "_wall_dedupe"})
SHARE_RATE_NS = "wrapped_share_rate"
SHARE_TTL_S = 400 * 86400
MAX_WALL_ENTRIES = 200
MAX_SHARE_BYTES = 120_000
SHARE_RATE_USER_LIMIT = 30
SHARE_RATE_GLOBAL_LIMIT = 600
SHARE_RATE_WINDOW_S = 3600

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{12}$")
_PROVIDER_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_EMAIL_RE = re.compile(r"\S+@\S+\.\S+")
_SPEND_KEY_RE = re.compile(r"(spend|cost|usd|micro|topup|grant|price)", re.I)
_HIDE_SPEND_KEEP_KEYS = frozenset({"hide_spend", "priced_providers_count", "unpriced_providers_count"})

WALL_SORTS = ("newest", "saved", "apis")

ARCHETYPE_ACCENTS: dict[str, str] = {
    "polyglot": "#118453",
    "agent_fleet": "#1D4ED8",
    "night_owl": "#4338CA",
    "talent_scout": "#7E22CE",
    "lead_machine": "#B45309",
    "signal_hunter": "#BE185D",
    "deep_researcher": "#334155",
    "penny_pincher": "#0F766E",
}

PLANS_PATH = Path(__file__).resolve().parents[1] / "catalog" / "provider_plans.json"
LOGOS_DIR = Path(__file__).resolve().parents[1] / "web" / "logos"
PIXEL_FONT_PATH = Path(__file__).resolve().parents[1] / "web" / "media" / "home-v2" / "fonts" / "GeistPixel-400.woff2"

_FONT_CANDIDATES: dict[str, tuple[str, ...]] = {
    "pixel": (
        str(PIXEL_FONT_PATH),
        "/System/Library/Fonts/SFNSMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
        "/System/Library/Fonts/Menlo.ttc",
    ),
    "sans_bold": (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ),
    "sans": (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/System/Library/Fonts/SFNS.ttf",
    ),
    "mono": (
        "/System/Library/Fonts/SFNSMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
        "/System/Library/Fonts/Menlo.ttc",
    ),
}

_AGENT_LABELS: dict[str, str] = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "cursor": "Cursor",
    "openclaw": "OpenClaw",
    "mcp": "MCP",
    "claude-connector": "Claude Connector",
    "cli": "CLI",
    "direct-api": "Direct API",
    "hermes": "Hermes",
    "windsurf": "Windsurf",
    "cline": "Cline",
    "aider": "Aider",
}

_TALENT_PLATFORMS = frozenset({"jobs", "indeed", "remoteok", "weworkremotely", "glassdoor"})
_TALENT_PROVIDERS = frozenset({
    "hirebase", "jobspipe", "theirstack", "ashby", "greenhouse", "lever",
    "workable", "smartrecruiters", "mobiusengine-jobs",
})
_LEAD_PLATFORMS = frozenset({"people", "companies", "creators", "crunchbase"})
_SIGNAL_CATEGORIES = frozenset({"Social", "Advertising", "Community", "Reviews & Apps"})
_RESEARCH_CATEGORIES = frozenset({"SEO/AEO", "Research & public data", "Market data"})
_RESEARCH_PROVIDERS = frozenset({
    "exa", "tavily", "perplexity", "firecrawl", "crawl4ai", "diffbot",
    "serpapi", "dataforseo", "bravesearch", "serper", "linkup", "valyu", "you",
})


class WrappedError(ValueError):
    """Raised when a wrapped share request cannot be stored."""


@lru_cache(maxsize=1)
def load_provider_plans() -> dict[str, dict[str, Any]]:
    """Load the URL-cited monthly entry-plan dataset keyed by catalog provider slug."""
    if not PLANS_PATH.exists():
        return {}
    rows = json.loads(PLANS_PATH.read_text(encoding="utf-8"))
    return {str(row["provider"]): dict(row) for row in rows if isinstance(row, dict) and row.get("provider")}


def plans_verified_date() -> str | None:
    """Most recent verification date across `provider_plans.json`."""
    dates = [str(r["verified_date"]) for r in load_provider_plans().values() if r.get("verified_date")]
    return max(dates) if dates else None


def _provider_display_name(provider: str, plans: dict[str, dict[str, Any]]) -> str:
    plan = plans.get(provider)
    if plan and plan.get("display_name"):
        return str(plan["display_name"])
    known = oauth_providers.get(provider)
    if known is not None:
        return known.display_name
    return provider


def _provider_logo(provider: str) -> str | None:
    if not _PROVIDER_SLUG_RE.fullmatch(provider):
        return None
    if (LOGOS_DIR / f"{provider}.svg").is_file():
        return f"/logos/{provider}.svg"
    return None


def _agent_display_name(client: str) -> str:
    if client in _AGENT_LABELS:
        return _AGENT_LABELS[client]
    return client.replace("-", " ").title()


def _format_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(microsecond=0).isoformat() + "Z"


def _parse_day(raw: Any) -> date | None:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if raw is None:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _hour_expr(dialect: str, col):
    if dialect == "postgresql":
        return cast(extract("hour", col), Integer)
    return cast(func.strftime("%H", col), Integer)


def _routed_benchmark_usd(catalog: catalog_store.Catalog, endpoint_id: str) -> float | None:
    """Conservative benchmark price (USD) for a routed capability: median of verified routed
    children prices, falling back to the midpoint of `cost_range_usd`."""
    ep = catalog.by_id.get(endpoint_id)
    if not ep:
        return None
    child_prices: list[float] = []
    for cid in ep.get("routed_children") or ():
        child = catalog.by_id.get(cid)
        if not child:
            continue
        cv = catalog.cost_view(child.get("cost"), child.get("provider"))
        if cv and cv.get("usd") is not None:
            child_prices.append(float(cv["usd"]))
    if child_prices:
        return float(statistics.median(child_prices))
    rng = ep.get("cost_range_usd")
    if isinstance(rng, list) and len(rng) == 2 and rng[0] is not None and rng[1] is not None:
        return float((rng[0] + rng[1]) / 2.0)
    return None


def _cache_key(org_id: int, scope: str, user_email: str | None) -> str:
    if scope == "me" and user_email:
        digest = hashlib.sha256(user_email.strip().lower().encode("utf-8")).hexdigest()[:16]
        return f"org:{org_id}:me:{digest}"
    return f"org:{org_id}:team"


def _longest_streak_with_end(days: list[date]) -> tuple[int, date | None]:
    if not days:
        return 0, None
    ordered = sorted(set(days))
    best = 1
    best_end = ordered[0]
    current = 1
    for prev, nxt in zip(ordered, ordered[1:]):
        if (nxt - prev).days == 1:
            current += 1
            if current >= best:
                best = current
                best_end = nxt
        else:
            current = 1
    return best, best_end


def _longest_streak(days: list[date]) -> int:
    return _longest_streak_with_end(days)[0]


def classify_archetype(
    *,
    has_activity: bool,
    calls: int,
    distinct_providers: int,
    agents: list[dict[str, Any]],
    hourly_utc: list[int],
    cached_hits: int,
    routed_calls: int,
    routing_saved_usd: float,
    talent_calls: int,
    lead_calls: int,
    signal_calls: int,
    research_calls: int,
) -> dict[str, str]:
    """Deterministic 8-archetype classifier with zero spend figures in proof_stat."""
    if not has_activity or calls <= 0:
        return {
            "id": "polyglot",
            "title": "The Polyglot",
            "tagline": "One key ready to stitch specialized APIs together.",
            "proof_stat": "Ready for your first API call",
        }

    non_direct_agents = [a for a in agents if a["client"] not in ("direct-api", "cli")]
    distinct_agents = len(non_direct_agents)
    agent_calls = sum(int(a["calls"]) for a in non_direct_agents)
    agent_share = agent_calls / calls

    night_calls = sum(hourly_utc[h] for h in (22, 23, 0, 1, 2, 3, 4, 5))
    night_share = night_calls / calls
    talent_share = talent_calls / calls
    lead_share = lead_calls / calls
    signal_share = signal_calls / calls
    research_share = research_calls / calls
    cache_share = cached_hits / calls
    route_share = routed_calls / calls
    opt_share = min(1.0, (cached_hits + routed_calls) / calls)

    max_domain_share = max(talent_share, lead_share, signal_share, research_share)
    if distinct_providers >= 8 and max_domain_share < 0.50:
        return {
            "id": "polyglot",
            "title": "The Polyglot",
            "tagline": "You stitch together many specialized APIs behind one unified key.",
            "proof_stat": f"{distinct_providers} distinct providers wired through one key",
        }

    if distinct_agents >= 3 or (distinct_agents >= 2 and agent_share >= 0.70):
        return {
            "id": "agent_fleet",
            "title": "The Agent Fleet Commander",
            "tagline": "You run a coordinated multi-agent stack through a single gateway.",
            "proof_stat": f"{distinct_agents} AI agent runtimes active across {calls:,} calls",
        }

    if calls >= 10 and night_share >= 0.35:
        return {
            "id": "night_owl",
            "title": "The Night Owl Orchestrator",
            "tagline": "Your agents ship their heaviest runs while everyone else sleeps.",
            "proof_stat": f"{round(night_share * 100)}% of calls ran between 22:00 and 05:59 UTC",
        }

    if talent_share >= 0.30:
        return {
            "id": "talent_scout",
            "title": "The Talent Scout",
            "tagline": "You mine job boards, hiring signals, and candidate graphs on autopilot.",
            "proof_stat": f"{round(talent_share * 100)}% of calls targeted hiring and talent data",
        }

    if lead_share >= 0.35:
        return {
            "id": "lead_machine",
            "title": "The Lead Machine",
            "tagline": "You turn raw domains and names into verified pipelines at scale.",
            "proof_stat": f"{round(lead_share * 100)}% of calls went to people and company enrichment",
        }

    if signal_share >= 0.35:
        return {
            "id": "signal_hunter",
            "title": "The Signal Hunter",
            "tagline": "You track live social, review, and ad signals before the market reacts.",
            "proof_stat": f"{round(signal_share * 100)}% of calls tracked social, ad, and community signals",
        }

    if research_share >= 0.35:
        return {
            "id": "deep_researcher",
            "title": "The Deep Researcher",
            "tagline": "You crawl the open web, search indices, and papers to ground every answer.",
            "proof_stat": f"{round(research_share * 100)}% of calls went to web search, crawl, and research",
        }

    if (calls >= 10 and (cache_share >= 0.25 or route_share >= 0.35)) or (routing_saved_usd > 0 and routed_calls > 0):
        return {
            "id": "penny_pincher",
            "title": "The Penny Pincher",
            "tagline": "You squeeze maximum value out of cheapest-first routing and archive cache hits.",
            "proof_stat": f"{round(opt_share * 100)}% of calls used cache hits or cheapest-first routing",
        }

    return {
        "id": "polyglot",
        "title": "The Polyglot",
        "tagline": "You stitch together many specialized APIs behind one unified key.",
        "proof_stat": f"{distinct_providers} distinct providers wired through one key",
    }


async def get_org_wrapped(
    db: AsyncSession,
    org: Org,
    *,
    scope: str = "team",
    user_email: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Compute (or return cached) all-time Treg Wrapped telemetry for an org and scope."""
    ck = _cache_key(org.id, scope, user_email)
    if use_cache:
        cached = await ratestore.kv_get(db, CACHE_NS, ck)
        if isinstance(cached, dict) and cached.get("identity", {}).get("window") == "all" and "journey" in cached:
            return cached

    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(text("SET LOCAL jit = off"))

    call_where = [CallRecord.org_id == org.id, CallRecord.kind == "call"]
    local_run_where = [CallRecord.org_id == org.id, CallRecord.kind == "local_run"]
    server_run_where = [RunRecord.org_id == org.id]
    if scope == "me" and user_email is not None:
        call_where.append(CallRecord.user_email == user_email)
        local_run_where.append(CallRecord.user_email == user_email)
        server_run_where.append(RunRecord.user_email == user_email)

    # 1. Authoritative all-time spend from LedgerEntry (team scope).
    ledger_settle_micro = 0
    ledger_topup_micro = 0
    ledger_grant_micro = 0
    if scope == "team":
        ledger_rows = (
            await db.execute(
                select(
                    LedgerEntry.kind,
                    func.coalesce(func.sum(LedgerEntry.amount_micro), 0),
                )
                .where(
                    LedgerEntry.org_id == org.id,
                    LedgerEntry.kind.in_(("settle", "topup", "grant")),
                )
                .group_by(LedgerEntry.kind)
            )
        ).all()
        by_kind = {str(k): int(v or 0) for k, v in ledger_rows}
        ledger_settle_micro = max(0, -by_kind.get("settle", 0))
        ledger_topup_micro = max(0, by_kind.get("topup", 0))
        ledger_grant_micro = max(0, by_kind.get("grant", 0))

    # 2. Single-pass CallRecord summary aggregate.
    is_routed = or_(
        CallRecord.credential_tier == "routed",
        CallRecord.provider == "treg",
        CallRecord.endpoint_id.like("treg.%"),
    )
    summary_row = (
        await db.execute(
            select(
                func.count().label("calls"),
                func.coalesce(func.sum(CallRecord.cost_charged_micro), 0).label("call_spend_micro"),
                func.min(
                    case((CallRecord.cost_charged_micro > 0, CallRecord.cost_charged_micro), else_=None)
                ).label("min_paid_micro"),
                func.max(
                    case((CallRecord.cost_charged_micro > 0, CallRecord.cost_charged_micro), else_=None)
                ).label("max_paid_micro"),
                func.coalesce(func.sum(CallRecord.response_bytes), 0).label("total_response_bytes"),
                func.min(CallRecord.created_at).label("first_call_at"),
                func.coalesce(func.sum(case((is_routed, 1), else_=0)), 0).label("routed_calls"),
                func.coalesce(func.sum(case((CallRecord.hit.is_not(None), 1), else_=0)), 0).label("evaluable_hits"),
                func.coalesce(func.sum(case((CallRecord.hit.is_(True), 1), else_=0)), 0).label("hit_count"),
                func.coalesce(func.sum(case((CallRecord.cached.is_(True), 1), else_=0)), 0).label("cached_hits"),
                func.coalesce(
                    func.sum(case((CallRecord.credential_tier.in_(("credential", "tool")), 1), else_=0)), 0
                ).label("own_key_calls"),
                func.coalesce(
                    func.sum(case((CallRecord.credential_tier == "platform", 1), else_=0)), 0
                ).label("platform_calls"),
                func.coalesce(
                    func.sum(case((CallRecord.refused_by == "cap", 1), else_=0)), 0
                ).label("caps_triggered"),
            ).where(*call_where)
        )
    ).one()

    total_calls = int(summary_row.calls or 0)
    call_spend_micro = max(0, int(summary_row.call_spend_micro or 0))
    total_spend_micro = ledger_settle_micro if scope == "team" else call_spend_micro
    min_paid_micro = int(summary_row.min_paid_micro) if summary_row.min_paid_micro is not None else None
    max_paid_micro = int(summary_row.max_paid_micro) if summary_row.max_paid_micro is not None else None
    total_response_bytes = int(summary_row.total_response_bytes or 0)
    first_call_dt: datetime | None = summary_row.first_call_at
    routed_calls = int(summary_row.routed_calls or 0)
    direct_calls = max(0, total_calls - routed_calls)
    evaluable_hits = int(summary_row.evaluable_hits or 0)
    hit_count = int(summary_row.hit_count or 0)
    hit_rate = round(hit_count / evaluable_hits, 4) if evaluable_hits >= 20 else None
    cached_hits = int(summary_row.cached_hits or 0)
    own_key_calls = int(summary_row.own_key_calls or 0)
    platform_calls = int(summary_row.platform_calls or 0)
    caps_triggered = int(summary_row.caps_triggered or 0)

    # 3. Earliest call details (single LIMIT 1 lookup).
    first_endpoint: str | None = None
    first_call_row: Any = None
    if total_calls > 0:
        first_call_row = (
            await db.execute(
                select(
                    CallRecord.created_at,
                    CallRecord.endpoint_id,
                    CallRecord.tool_name,
                    CallRecord.provider,
                    CallRecord.client,
                    CallRecord.cost_charged_micro,
                    CallRecord.duration_ms,
                    CallRecord.status_code,
                )
                .where(*call_where)
                .order_by(CallRecord.created_at.asc(), CallRecord.id.asc())
                .limit(1)
            )
        ).first()
        if first_call_row is not None:
            first_endpoint = first_call_row[1] or first_call_row[2] or None

    # 4. Runs: local_run CallRecords + server RunRecords.
    local_runs = int(
        (await db.execute(select(func.count()).select_from(CallRecord).where(*local_run_where))).scalar_one() or 0
    )
    server_runs = int(
        (await db.execute(select(func.count()).select_from(RunRecord).where(*server_run_where))).scalar_one() or 0
    )
    total_runs = local_runs + server_runs

    # 5. Provider breakdown (excluding routed meta-provider "treg").
    plans = load_provider_plans()
    provider_rows = (
        await db.execute(
            select(
                CallRecord.provider,
                func.count().label("calls"),
                func.coalesce(func.sum(CallRecord.cost_charged_micro), 0).label("spend_micro"),
            )
            .where(
                *call_where,
                CallRecord.provider.is_not(None),
                CallRecord.provider != "",
                CallRecord.provider != "treg",
            )
            .group_by(CallRecord.provider)
        )
    ).all()
    provider_sorted = sorted(
        ((str(p), int(c or 0), max(0, int(s or 0))) for p, c, s in provider_rows),
        key=lambda row: (-row[1], -row[2], row[0]),
    )
    distinct_providers = len(provider_sorted)
    total_provider_calls = sum(c for _, c, _ in provider_sorted)
    top_providers = [
        {
            "provider": p,
            "display_name": _provider_display_name(p, plans),
            "calls": c,
            "spend_micro": s,
            "share": round(c / total_provider_calls, 4) if total_provider_calls > 0 else 0.0,
            "logo": _provider_logo(p),
        }
        for p, c, s in provider_sorted[:10]
    ]
    tail_providers = provider_sorted[10:]
    other_providers_count = len(tail_providers)
    other_providers_calls = sum(c for _, c, _ in tail_providers)
    other_providers_share = (
        round(other_providers_calls / total_provider_calls, 4) if total_provider_calls > 0 else 0.0
    )

    # 6. Endpoint & category breakdown.
    catalog = catalog_store.load()
    ep_expr = func.coalesce(func.nullif(CallRecord.endpoint_id, ""), CallRecord.tool_name)
    endpoint_rows = (
        await db.execute(
            select(
                ep_expr.label("ep"),
                CallRecord.provider,
                func.count().label("calls"),
                func.coalesce(func.sum(CallRecord.cost_charged_micro), 0).label("spend_micro"),
            )
            .where(*call_where)
            .group_by(ep_expr, CallRecord.provider)
        )
    ).all()

    ep_agg: dict[str, dict[str, Any]] = {}
    cat_agg: dict[str, list[int]] = {}
    talent_calls = 0
    lead_calls = 0
    signal_calls = 0
    research_calls = 0

    for ep_raw, prov, c_raw, s_raw in endpoint_rows:
        eid = str(ep_raw or "")
        if not eid:
            continue
        c = int(c_raw or 0)
        s = max(0, int(s_raw or 0))
        cur = ep_agg.get(eid)
        if cur is None:
            meta = catalog.by_id.get(eid) or {}
            cur = {
                "endpoint_id": eid,
                "provider": prov or meta.get("provider"),
                "display_name": str(meta.get("name") or eid),
                "capability": meta.get("capability"),
                "calls": 0,
                "spend_micro": 0,
            }
            ep_agg[eid] = cur
        cur["calls"] += c
        cur["spend_micro"] += s

        meta = catalog.by_id.get(eid) or {}
        platform = str(meta.get("platform") or "")
        plat_info = catalog.platforms.get(platform) or {}
        category = str(plat_info.get("category") or meta.get("domain") or ("Custom Tools" if not meta else "Other"))
        bucket = cat_agg.setdefault(category, [0, 0])
        bucket[0] += c
        bucket[1] += s

        cap = str(meta.get("capability") or "")
        prov_str = str(prov or meta.get("provider") or "")
        if platform in _TALENT_PLATFORMS or prov_str in _TALENT_PROVIDERS or cap.startswith("jobs."):
            talent_calls += c
        elif platform in _LEAD_PLATFORMS or cap.startswith(("people.", "companies.", "creators.")):
            lead_calls += c
        elif category in _SIGNAL_CATEGORIES:
            signal_calls += c
        elif category in _RESEARCH_CATEGORIES or prov_str in _RESEARCH_PROVIDERS:
            research_calls += c

    distinct_endpoints = len(ep_agg)
    ep_sorted = sorted(ep_agg.values(), key=lambda r: (-r["calls"], -r["spend_micro"], r["endpoint_id"]))
    top_endpoints = [
        {**r, "share": round(r["calls"] / total_calls, 4) if total_calls > 0 else 0.0}
        for r in ep_sorted[:10]
    ]
    categories = [
        {
            "category": cat,
            "calls": vals[0],
            "spend_micro": vals[1],
            "share": round(vals[0] / total_calls, 4) if total_calls > 0 else 0.0,
        }
        for cat, vals in sorted(cat_agg.items(), key=lambda kv: (-kv[1][0], kv[0]))
    ]

    # 7. Agents breakdown (CallRecord.client).
    client_rows = (
        await db.execute(
            select(CallRecord.client, func.count().label("calls"))
            .where(*call_where)
            .group_by(CallRecord.client)
        )
    ).all()
    client_counts: dict[str, int] = {}
    for raw_client, c_raw in client_rows:
        slug = (raw_client or "").strip() or "direct-api"
        client_counts[slug] = client_counts.get(slug, 0) + int(c_raw or 0)
    agents = [
        {
            "client": slug,
            "display_name": _agent_display_name(slug),
            "calls": c,
            "share": round(c / total_calls, 4) if total_calls > 0 else 0.0,
        }
        for slug, c in sorted(client_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    # 8. Rhythm: hourly UTC (24 buckets) + daily counts (weekdays, last 28 days, streak, busiest day).
    hour_col = _hour_expr(dialect, CallRecord.created_at)
    hour_rows = (
        await db.execute(
            select(hour_col.label("hr"), func.count().label("calls"))
            .where(*call_where)
            .group_by(hour_col)
        )
    ).all()
    hourly_utc = [0] * 24
    for hr_raw, c_raw in hour_rows:
        if hr_raw is not None:
            hr = int(hr_raw)
            if 0 <= hr < 24:
                hourly_utc[hr] += int(c_raw or 0)
    peak_hour_utc = max(range(24), key=lambda h: (hourly_utc[h], -h)) if sum(hourly_utc) > 0 else None

    day_col = func.date(CallRecord.created_at)
    day_rows = (
        await db.execute(
            select(day_col.label("d"), func.count().label("calls"))
            .where(*call_where)
            .group_by(day_col)
        )
    ).all()
    daily_counts: dict[date, int] = {}
    for d_raw, c_raw in day_rows:
        d_val = _parse_day(d_raw)
        if d_val is not None:
            daily_counts[d_val] = daily_counts.get(d_val, 0) + int(c_raw or 0)

    weekdays = [0] * 7
    for d_val, c_val in daily_counts.items():
        weekdays[d_val.weekday()] += c_val

    today_utc = utcnow_naive().date()
    start_28 = today_utc - timedelta(days=27)
    last_28_days = [
        {
            "day": (start_28 + timedelta(days=i)).isoformat(),
            "calls": daily_counts.get(start_28 + timedelta(days=i), 0),
            "active": daily_counts.get(start_28 + timedelta(days=i), 0) > 0,
        }
        for i in range(28)
    ]
    if daily_counts:
        best_day, best_calls = max(daily_counts.items(), key=lambda kv: (kv[1], kv[0]))
        busiest_day: dict[str, Any] | None = {"day": best_day.isoformat(), "calls": best_calls}
    else:
        busiest_day = None
    active_days = len(daily_counts)
    longest_streak_days, streak_end_day = _longest_streak_with_end(list(daily_counts.keys()))

    # 8b. Journey milestones & Call #1 origin telemetry (strictly real usage data).
    first_call_payload: dict[str, Any] | None = None
    day_one_calls = 0
    first_week_providers = 0
    days_span = 0
    first_vs_peak_multiplier: float | None = None
    milestones: list[dict[str, Any]] = []

    if first_call_row is not None and total_calls > 0:
        fc_dt: datetime | None = first_call_row[0] or first_call_dt
        fc_eid = str(first_call_row[1] or first_call_row[2] or "") or None
        fc_meta = catalog.by_id.get(fc_eid or "") or {}
        fc_prov_raw = str(first_call_row[3] or fc_meta.get("provider") or "").strip()
        fc_prov = fc_prov_raw or None
        fc_prov_name = (
            _provider_display_name(fc_prov, plans)
            if fc_prov and fc_prov != "treg"
            else ("treg" if fc_prov == "treg" else None)
        )
        fc_logo = _provider_logo(fc_prov) if fc_prov and fc_prov != "treg" else None
        fc_client_raw = str(first_call_row[4] or "").strip()
        fc_client = fc_client_raw or None
        fc_client_name = _agent_display_name(fc_client) if fc_client else None
        fc_cost_micro = first_call_row[5]
        fc_cost_usd = ledger.usd(max(0, int(fc_cost_micro))) if fc_cost_micro is not None else None
        fc_latency_ms = int(first_call_row[6]) if first_call_row[6] is not None else None
        fc_status = int(first_call_row[7]) if first_call_row[7] is not None else None
        fc_display = str(fc_meta.get("name") or fc_eid or "API call")

        first_call_payload = {
            "timestamp": _format_iso_utc(fc_dt),
            "endpoint_id": fc_eid,
            "display_name": fc_display,
            "provider": fc_prov,
            "provider_name": fc_prov_name,
            "logo": fc_logo,
            "client": fc_client,
            "client_display_name": fc_client_name,
            "cost_usd": fc_cost_usd,
            "latency_ms": fc_latency_ms,
            "status": fc_status,
        }

        if fc_dt is not None:
            first_day = fc_dt.date()
            day_one_calls = int(daily_counts.get(first_day, 0))
            week_end = fc_dt + timedelta(days=7)
            first_week_providers = int(
                (
                    await db.execute(
                        select(func.count(func.distinct(CallRecord.provider))).where(
                            *call_where,
                            CallRecord.created_at >= fc_dt,
                            CallRecord.created_at < week_end,
                            CallRecord.provider.is_not(None),
                            CallRecord.provider != "",
                            CallRecord.provider != "treg",
                        )
                    )
                ).scalar_one()
                or 0
            )
            last_day = max(daily_counts) if daily_counts else first_day
            days_span = max(1, (last_day - first_day).days + 1)

            if busiest_day is not None and day_one_calls > 0:
                first_vs_peak_multiplier = round(int(busiest_day["calls"]) / max(1, day_one_calls), 1)

            milestones.append(
                {
                    "kind": "first_call",
                    "label": "CALL #1",
                    "date_iso": first_day.isoformat(),
                    "value": fc_prov_name or fc_display,
                    "detail": f"{day_one_calls:,} call{'s' if day_one_calls != 1 else ''} on day 1",
                }
            )
            later: list[tuple[str, int, dict[str, Any]]] = []
            if first_week_providers > 0 and (days_span >= 2 or first_week_providers >= 2):
                wk_date = min(first_day + timedelta(days=6), last_day).isoformat()
                later.append(
                    (
                        wk_date,
                        1,
                        {
                            "kind": "first_week",
                            "label": "WEEK 1",
                            "date_iso": wk_date,
                            "value": f"{first_week_providers} API{'s' if first_week_providers != 1 else ''}",
                            "detail": "active in first week",
                        },
                    )
                )
            if busiest_day is not None and (
                busiest_day["day"] != first_day.isoformat() or int(busiest_day["calls"]) > 1
            ):
                peak_detail = (
                    f"{first_vs_peak_multiplier:g}x day 1"
                    if first_vs_peak_multiplier is not None and first_vs_peak_multiplier > 1.0
                    else "busiest day"
                )
                later.append(
                    (
                        str(busiest_day["day"]),
                        2,
                        {
                            "kind": "peak_day",
                            "label": "PEAK DAY",
                            "date_iso": str(busiest_day["day"]),
                            "value": f"{int(busiest_day['calls']):,} calls",
                            "detail": peak_detail,
                        },
                    )
                )
            if longest_streak_days >= 2 and streak_end_day is not None:
                later.append(
                    (
                        streak_end_day.isoformat(),
                        3,
                        {
                            "kind": "streak",
                            "label": "STREAK",
                            "date_iso": streak_end_day.isoformat(),
                            "value": f"{longest_streak_days}-day streak",
                            "detail": f"{active_days} active days",
                        },
                    )
                )
            later.sort(key=lambda item: (item[0], item[1]))
            for _, _, m_item in later[:3]:
                milestones.append(m_item)
            if len(milestones) < 2:
                prov_n = distinct_providers or (1 if fc_prov else 0)
                milestones.append(
                    {
                        "kind": "stack",
                        "label": "DAY 1 STACK",
                        "date_iso": last_day.isoformat(),
                        "value": (
                            f"{prov_n} API{'s' if prov_n != 1 else ''}"
                            if prov_n > 0
                            else f"{total_calls:,} call{'s' if total_calls != 1 else ''}"
                        ),
                        "detail": f"{total_calls:,} call{'s' if total_calls != 1 else ''} on 1 key",
                    }
                )

    journey: dict[str, Any] = {
        "first_call": first_call_payload,
        "day_one_calls": day_one_calls,
        "first_week_providers": first_week_providers,
        "days_span": days_span,
        "first_vs_peak_multiplier": first_vs_peak_multiplier,
        "milestones": milestones,
    }

    # 9. Cited savings math (distinct paid platform-tier providers + cheapest-first routing savings).
    platform_provider_rows = (
        await db.execute(
            select(
                CallRecord.provider,
                func.count().label("calls"),
                func.coalesce(func.sum(CallRecord.cost_charged_micro), 0).label("spend_micro"),
            )
            .where(
                *call_where,
                CallRecord.credential_tier == "platform",
                CallRecord.provider.is_not(None),
                CallRecord.provider != "",
                CallRecord.provider != "treg",
                CallRecord.refused_by.is_(None),
                or_(
                    CallRecord.cost_charged_micro > 0,
                    (CallRecord.status_code >= 200) & (CallRecord.status_code < 300),
                ),
            )
            .group_by(CallRecord.provider)
        )
    ).all()

    itemized: list[dict[str, Any]] = []
    priced_providers_count = 0
    unpriced_providers_count = 0
    subscriptions_avoided = 0.0

    for prov_raw, c_raw, s_raw in platform_provider_rows:
        prov = str(prov_raw)
        c = int(c_raw or 0)
        s = max(0, int(s_raw or 0))
        plan = plans.get(prov)
        entry_price = plan.get("entry_plan_usd_month") if plan else None
        if entry_price is not None:
            entry_val: float | None = float(entry_price)
            priced_providers_count += 1
            subscriptions_avoided += entry_val
        else:
            entry_val = None
            unpriced_providers_count += 1
        itemized.append(
            {
                "provider": prov,
                "display_name": _provider_display_name(prov, plans),
                "entry_plan_usd_month": entry_val,
                "plan_name": plan.get("plan_name") if plan else None,
                "billing_note": plan.get("billing_note") if plan else None,
                "source_url": plan.get("source_url") if plan else None,
                "verified_date": plan.get("verified_date") if plan else None,
                "calls": c,
                "spend_usd": ledger.usd(s),
            }
        )

    itemized.sort(
        key=lambda r: (
            r["entry_plan_usd_month"] is None,
            -(r["entry_plan_usd_month"] or 0.0),
            -r["calls"],
            r["provider"],
        )
    )
    subscriptions_avoided_usd_month = round(subscriptions_avoided, 2)
    keys_consolidated = len(itemized)

    # Cheapest-first routing savings: actual settled cost vs capability median benchmark.
    routed_ep_rows = (
        await db.execute(
            select(
                CallRecord.endpoint_id,
                func.count().label("calls"),
                func.coalesce(func.sum(CallRecord.cost_charged_micro), 0).label("spend_micro"),
            )
            .where(
                *call_where,
                is_routed,
                CallRecord.endpoint_id.is_not(None),
                CallRecord.refused_by.is_(None),
                CallRecord.status_code >= 200,
                CallRecord.status_code < 400,
            )
            .group_by(CallRecord.endpoint_id)
        )
    ).all()
    routing_saved = 0.0
    for eid_raw, c_raw, s_raw in routed_ep_rows:
        eid = str(eid_raw or "")
        benchmark = _routed_benchmark_usd(catalog, eid)
        if benchmark is None:
            continue
        actual_usd = max(0, int(s_raw or 0)) / 1_000_000
        routing_saved += max(0.0, benchmark * int(c_raw or 0) - actual_usd)
    routing_cheapest_first_saved_usd = round(routing_saved, 6)

    total_spend_usd = ledger.usd(total_spend_micro)
    avg_call_usd = ledger.usd(round(total_spend_micro / total_calls)) if total_calls > 0 else 0.0
    min_call_usd = ledger.usd(min_paid_micro) if min_paid_micro is not None else 0.0
    max_call_usd = ledger.usd(max_paid_micro) if max_paid_micro is not None else 0.0

    # Percentage savings (safe to show even when hide_spend is enabled).
    if subscriptions_avoided_usd_month > 0:
        span_days = max(1, (today_utc - first_call_dt.date()).days + 1) if first_call_dt else 1
        months_active = max(1.0, span_days / 30.0)
        monthly_spend_equiv = total_spend_usd / months_active
        if monthly_spend_equiv < subscriptions_avoided_usd_month:
            savings_pct: float | None = round(
                100.0 * (1.0 - (monthly_spend_equiv / subscriptions_avoided_usd_month)), 1
            )
        else:
            savings_pct = 0.0
    else:
        savings_pct = None

    has_activity = bool(total_calls > 0 or total_runs > 0 or total_spend_micro > 0)

    archetype = classify_archetype(
        has_activity=has_activity,
        calls=total_calls,
        distinct_providers=distinct_providers,
        agents=agents,
        hourly_utc=hourly_utc,
        cached_hits=cached_hits,
        routed_calls=routed_calls,
        routing_saved_usd=routing_cheapest_first_saved_usd,
        talent_calls=talent_calls,
        lead_calls=lead_calls,
        signal_calls=signal_calls,
        research_calls=research_calls,
    )

    totals: dict[str, Any] = {
        "calls": total_calls,
        "runs": total_runs,
        "total_spend_micro": total_spend_micro,
        "total_spend_usd": total_spend_usd,
        "avg_call_usd": avg_call_usd,
        "min_call_usd": min_call_usd,
        "max_call_usd": max_call_usd,
        "distinct_providers": distinct_providers,
        "distinct_endpoints": distinct_endpoints,
        "total_response_bytes": total_response_bytes,
    }
    if scope == "team":
        totals["total_topup_micro"] = ledger_topup_micro
        totals["total_topup_usd"] = ledger.usd(ledger_topup_micro)
        totals["total_grant_micro"] = ledger_grant_micro
        totals["total_grant_usd"] = ledger.usd(ledger_grant_micro)

    payload: dict[str, Any] = {
        "identity": {
            "org_name": org.name,
            "org_slug": org.slug,
            "scope": scope,
            "window": "all",
            "first_call_at": _format_iso_utc(first_call_dt),
            "first_endpoint": first_endpoint,
            "has_activity": has_activity,
        },
        "totals": totals,
        "top_providers": top_providers,
        "other_providers_count": other_providers_count,
        "other_providers_calls": other_providers_calls,
        "other_providers_share": other_providers_share,
        "top_endpoints": top_endpoints,
        "categories": categories,
        "agents": agents,
        "rhythm": {
            "hourly_utc": hourly_utc,
            "peak_hour_utc": peak_hour_utc,
            "weekdays": weekdays,
            "last_28_days": last_28_days,
            "busiest_day": busiest_day,
            "longest_streak_days": longest_streak_days,
            "active_days": active_days,
        },
        "routing": {
            "routed_calls": routed_calls,
            "direct_calls": direct_calls,
            "hit_rate": hit_rate,
            "cached_hits": cached_hits,
            "own_key_calls": own_key_calls,
            "platform_calls": platform_calls,
            "caps_triggered": caps_triggered,
        },
        "savings": {
            "subscriptions_avoided_usd_month": subscriptions_avoided_usd_month,
            "itemized": itemized,
            "priced_providers_count": priced_providers_count,
            "unpriced_providers_count": unpriced_providers_count,
            "routing_cheapest_first_saved_usd": routing_cheapest_first_saved_usd,
            "keys_consolidated": keys_consolidated,
            "savings_pct": savings_pct,
            "verified_date": plans_verified_date(),
        },
        "archetype": archetype,
        "journey": journey,
    }

    if use_cache:
        await ratestore.kv_put(db, CACHE_NS, ck, payload, ttl_s=CACHE_TTL_S)
    return payload


def _sanitize_display_name(raw: str) -> str:
    cleaned = _EMAIL_RE.sub("", str(raw or ""))
    cleaned = re.sub(r"[\x00-\x1f\x7f<>\"'`]+", " ", cleaned)
    cleaned = " ".join(cleaned.split())[:40].strip()
    return cleaned or "Treg Builder"


def _strip_spend_keys(value: Any) -> Any:
    """Defense-in-depth recursive stripper: removes any dict key referencing spend, cost, USD,
    micro-USD, topup, grant, or price while preserving non-monetary flag/count keys."""
    if isinstance(value, dict):
        return {
            k: _strip_spend_keys(v)
            for k, v in value.items()
            if k in _HIDE_SPEND_KEEP_KEYS or not _SPEND_KEY_RE.search(k)
        }
    if isinstance(value, list):
        return [_strip_spend_keys(v) for v in value]
    return value


def sanitize_share_snapshot(
    report: dict[str, Any],
    *,
    token: str,
    hide_spend: bool,
    anonymous: bool,
    show_on_wall: bool,
) -> dict[str, Any]:
    """Build a public, privacy-sanitized frozen snapshot from a server-computed wrapped report."""
    ident = report["identity"]
    display_name = "Anonymous Builder" if anonymous else _sanitize_display_name(ident.get("org_name", ""))
    public_identity: dict[str, Any] = {
        "display_name": display_name,
        "org_name": display_name,
        "scope": ident["scope"],
        "window": "all",
        "first_call_at": ident.get("first_call_at"),
        "first_endpoint": ident.get("first_endpoint"),
        "has_activity": bool(ident.get("has_activity")),
    }

    totals = dict(report["totals"])
    top_providers = [dict(row) for row in report["top_providers"]]
    top_endpoints = [dict(row) for row in report["top_endpoints"]]
    categories = [dict(row) for row in report["categories"]]
    savings = dict(report["savings"])
    savings["itemized"] = [dict(row) for row in savings.get("itemized") or ()]

    if hide_spend:
        for row in savings["itemized"]:
            row["has_monthly_plan"] = row.get("entry_plan_usd_month") is not None
            row.pop("billing_note", None)
        totals = _strip_spend_keys(totals)
        top_providers = _strip_spend_keys(top_providers)
        top_endpoints = _strip_spend_keys(top_endpoints)
        categories = _strip_spend_keys(categories)
        savings = _strip_spend_keys(savings)

    journey_src = report.get("journey")
    journey_copy: dict[str, Any] | None = None
    if isinstance(journey_src, dict):
        journey_copy = dict(journey_src)
        if isinstance(journey_src.get("first_call"), dict):
            fc_copy = dict(journey_src["first_call"])
            if hide_spend:
                fc_copy = _strip_spend_keys(fc_copy)
            journey_copy["first_call"] = fc_copy
        if isinstance(journey_src.get("milestones"), list):
            journey_copy["milestones"] = [dict(m) for m in journey_src["milestones"] if isinstance(m, dict)]
        if hide_spend:
            journey_copy = _strip_spend_keys(journey_copy)

    snapshot: dict[str, Any] = {
        "v": 1,
        "token": token,
        "created_at": _format_iso_utc(utcnow_naive()),
        "display_name": display_name,
        "anonymous": bool(anonymous),
        "hide_spend": bool(hide_spend),
        "show_on_wall": bool(show_on_wall),
        "identity": public_identity,
        "totals": totals,
        "top_providers": top_providers,
        "other_providers_count": int(report.get("other_providers_count") or 0),
        "other_providers_calls": int(report.get("other_providers_calls") or 0),
        "other_providers_share": float(report.get("other_providers_share") or 0.0),
        "top_endpoints": top_endpoints,
        "categories": categories,
        "agents": [dict(a) for a in report["agents"]],
        "rhythm": dict(report["rhythm"]),
        "routing": dict(report["routing"]),
        "savings": savings,
        "archetype": dict(report["archetype"]),
    }
    if journey_copy is not None:
        snapshot["journey"] = journey_copy

    if hide_spend:
        snapshot = _strip_spend_keys(snapshot)

    encoded = json.dumps(snapshot, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_SHARE_BYTES:
        raise WrappedError("wrapped snapshot exceeds maximum size")
    return snapshot


def _wall_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Compact public row for `/wrapped/wall.json` (zero emails, zero org IDs)."""
    hide_spend = bool(snapshot.get("hide_spend"))
    row: dict[str, Any] = {
        "token": snapshot["token"],
        "created_at": snapshot["created_at"],
        "display_name": snapshot["display_name"],
        "scope": snapshot["identity"]["scope"],
        "anonymous": bool(snapshot.get("anonymous")),
        "hide_spend": hide_spend,
        "calls": int(snapshot["totals"].get("calls") or 0),
        "distinct_providers": int(snapshot["totals"].get("distinct_providers") or 0),
        "archetype": {
            "id": snapshot["archetype"]["id"],
            "title": snapshot["archetype"]["title"],
        },
        "top_providers": [
            {
                "provider": p["provider"],
                "display_name": p["display_name"],
                "share": p["share"],
                "logo": p.get("logo"),
            }
            for p in (snapshot.get("top_providers") or [])[:3]
        ],
        "keys_consolidated": int(snapshot["savings"].get("keys_consolidated") or 0),
        "priced_providers_count": int(snapshot["savings"].get("priced_providers_count") or 0),
        "savings_pct": snapshot["savings"].get("savings_pct"),
    }
    if not hide_spend:
        row["total_spend_usd"] = snapshot["totals"].get("total_spend_usd")
        row["subscriptions_avoided_usd_month"] = snapshot["savings"].get("subscriptions_avoided_usd_month")
    return row


async def create_share(
    db: AsyncSession,
    org: Org,
    *,
    scope: str,
    user_email: str,
    hide_spend: bool,
    anonymous: bool,
    show_on_wall: bool,
) -> dict[str, Any]:
    """Compute a live report, freeze a sanitized snapshot in `ratestore`, and optionally add it to
    the public Wrapped Wall (deduplicated per org and scope)."""
    report = await get_org_wrapped(db, org, scope=scope, user_email=user_email, use_cache=False)

    # Generate an opaque 12-character URL-safe token with collision check.
    token = secrets.token_urlsafe(9)
    while token in _RESERVED_SHARE_KEYS or await ratestore.kv_get(db, SHARE_NS, token) is not None:
        token = secrets.token_urlsafe(9)

    snapshot = sanitize_share_snapshot(
        report,
        token=token,
        hide_spend=hide_spend,
        anonymous=anonymous,
        show_on_wall=show_on_wall,
    )
    await ratestore.kv_put(db, SHARE_NS, token, snapshot, ttl_s=SHARE_TTL_S)

    if show_on_wall:
        dedupe_key = f"{org.id}:{scope}"
        dedupe_map = dict((await ratestore.kv_get(db, SHARE_META_NS, SHARE_DEDUPE_KEY)) or {})
        prev_token = dedupe_map.get(dedupe_key)

        wall_doc = await ratestore.kv_get(db, SHARE_META_NS, SHARE_WALL_KEY)
        rows = [
            r for r in list((wall_doc or {}).get("rows") or [])
            if isinstance(r, dict) and r.get("token") not in (prev_token, token)
        ]
        rows.insert(0, _wall_summary(snapshot))
        rows = rows[:MAX_WALL_ENTRIES]

        live_tokens = {r["token"] for r in rows}
        dedupe_map[dedupe_key] = token
        dedupe_map = {k: v for k, v in dedupe_map.items() if v in live_tokens}

        await ratestore.kv_put(db, SHARE_META_NS, SHARE_WALL_KEY, {"rows": rows}, ttl_s=SHARE_TTL_S)
        await ratestore.kv_put(db, SHARE_META_NS, SHARE_DEDUPE_KEY, dedupe_map, ttl_s=SHARE_TTL_S)

    return snapshot


async def get_share(db: AsyncSession, token: str) -> dict[str, Any] | None:
    if not TOKEN_RE.fullmatch(token or "") or token in _RESERVED_SHARE_KEYS:
        return None
    found = await ratestore.kv_get(db, SHARE_NS, token)
    if not (
        isinstance(found, dict)
        and found.get("v") == 1
        and found.get("token") == token
        and isinstance(found.get("identity"), dict)
    ):
        return None
    return found


async def get_wall(db: AsyncSession, sort: str = "newest") -> list[dict[str, Any]]:
    """Return privacy-sanitized public Wrapped Wall entries sorted by newest, saved, or apis."""
    doc = await ratestore.kv_get(db, SHARE_META_NS, SHARE_WALL_KEY)
    raw_rows = list((doc or {}).get("rows") or [])
    rows = [_sanitize_wall_row(r) for r in raw_rows if isinstance(r, dict) and r.get("token")]
    mode = sort if sort in WALL_SORTS else "newest"
    if mode == "saved":
        visible = [
            r for r in rows
            if not r["hide_spend"] and isinstance(r.get("subscriptions_avoided_usd_month"), (int, float))
        ]
        hidden = [
            r for r in rows
            if r["hide_spend"] or not isinstance(r.get("subscriptions_avoided_usd_month"), (int, float))
        ]
        visible.sort(key=lambda r: (-float(r["subscriptions_avoided_usd_month"]), -int(r["calls"])))
        return visible + hidden
    if mode == "apis":
        return sorted(rows, key=lambda r: (-int(r["distinct_providers"]), -int(r["calls"])))
    return rows


def _sanitize_wall_row(row: dict[str, Any]) -> dict[str, Any]:
    hide_spend = bool(row.get("hide_spend"))
    arch = row.get("archetype") if isinstance(row.get("archetype"), dict) else {}
    out: dict[str, Any] = {
        "token": str(row.get("token") or ""),
        "created_at": row.get("created_at"),
        "display_name": "Anonymous Builder" if row.get("anonymous") else _sanitize_display_name(str(row.get("display_name") or "")),
        "scope": str(row.get("scope") or "team"),
        "anonymous": bool(row.get("anonymous")),
        "hide_spend": hide_spend,
        "calls": int(row.get("calls") or 0),
        "distinct_providers": int(row.get("distinct_providers") or 0),
        "archetype": {
            "id": str(arch.get("id") or "polyglot"),
            "title": str(arch.get("title") or "The Polyglot"),
        },
        "top_providers": [
            {
                "provider": str(p.get("provider") or ""),
                "display_name": str(p.get("display_name") or p.get("provider") or ""),
                "share": float(p.get("share") or 0.0),
                "logo": p.get("logo"),
            }
            for p in (row.get("top_providers") or [])[:3]
            if isinstance(p, dict)
        ],
        "keys_consolidated": int(row.get("keys_consolidated") or 0),
        "priced_providers_count": int(row.get("priced_providers_count") or 0),
        "savings_pct": row.get("savings_pct"),
    }
    if not hide_spend:
        if row.get("total_spend_usd") is not None:
            out["total_spend_usd"] = float(row["total_spend_usd"])
        if row.get("subscriptions_avoided_usd_month") is not None:
            out["subscriptions_avoided_usd_month"] = float(row["subscriptions_avoided_usd_month"])
    return out


async def wall_rank_for(db: AsyncSession, token: str, *, hide_spend: bool) -> dict[str, Any] | None:
    """Compute public wall rank for a just-shared token without exposing any other org's identity."""
    rows = await get_wall(db, sort="newest")
    if not rows:
        return None
    apis_sorted = sorted(rows, key=lambda r: (-int(r["distinct_providers"]), -int(r["calls"])))
    apis_rank = next((idx + 1 for idx, r in enumerate(apis_sorted) if r["token"] == token), None)
    if apis_rank is None:
        return None
    rank: dict[str, Any] = {"apis_rank": apis_rank, "wall_total": len(rows)}
    if not hide_spend:
        saved_sorted = [
            r for r in await get_wall(db, sort="saved")
            if not r["hide_spend"] and isinstance(r.get("subscriptions_avoided_usd_month"), (int, float))
        ]
        saved_rank = next((idx + 1 for idx, r in enumerate(saved_sorted) if r["token"] == token), None)
        if saved_rank is not None:
            rank["saved_rank"] = saved_rank
    return rank


@lru_cache(maxsize=64)
def _load_font(kind: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES.get(kind, ()):
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _strip_dollars(text_value: str) -> str:
    return text_value.replace("$", "")


def _truncate_text(draw: ImageDraw.ImageDraw, text_value: str, font, max_w: int) -> str:
    if draw.textlength(text_value, font=font) <= max_w:
        return text_value
    trimmed = text_value
    while len(trimmed) > 1 and draw.textlength(trimmed + "...", font=font) > max_w:
        trimmed = trimmed[:-1]
    return trimmed.rstrip() + "..."


def _wrap_lines(draw: ImageDraw.ImageDraw, text_value: str, font, max_w: int, max_lines: int = 2) -> list[str]:
    words = text_value.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
                if len(lines) >= max_lines:
                    break
            cur = word
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if len(lines) == max_lines:
        lines[-1] = _truncate_text(draw, lines[-1], font, max_w)
    return lines


def build_og_render_model(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly sanitized, privacy-safe render model for `GET /wrapped/og/{token}.png`."""
    hide_spend = bool(snapshot.get("hide_spend"))
    anonymous = bool(snapshot.get("anonymous"))
    display_label = "Anonymous Builder" if anonymous else _sanitize_display_name(
        str(snapshot.get("display_name") or (snapshot.get("identity") or {}).get("display_name") or "Treg Builder")
    )
    arch = snapshot.get("archetype") if isinstance(snapshot.get("archetype"), dict) else {}
    arch_id = str(arch.get("id") or "polyglot")
    if arch_id not in ARCHETYPE_ACCENTS:
        arch_id = "polyglot"
    accent = ARCHETYPE_ACCENTS[arch_id]
    arch_title = str(arch.get("title") or "The Polyglot")
    arch_tagline = str(arch.get("tagline") or "One key, every API, pay per call.")

    totals = snapshot.get("totals") or {}
    savings = snapshot.get("savings") or {}
    routing = snapshot.get("routing") or {}
    calls = int(totals.get("calls") or 0)
    distinct_providers = int(totals.get("distinct_providers") or 0)
    keys_consolidated = int(savings.get("keys_consolidated") or 0)
    routed_calls = int(routing.get("routed_calls") or 0)

    subs_raw = savings.get("subscriptions_avoided_usd_month")
    if not hide_spend and isinstance(subs_raw, (int, float)) and float(subs_raw) > 0:
        slot3 = {
            "value": f"${round(float(subs_raw)):,}/mo",
            "label": "SUBSCRIPTIONS AVOIDED",
            "accent": True,
        }
    elif keys_consolidated > 0:
        slot3 = {
            "value": f"{keys_consolidated} keys",
            "label": "KEYS CONSOLIDATED",
            "accent": True,
        }
    else:
        slot3 = {
            "value": f"{routed_calls:,}",
            "label": "ROUTED CALLS",
            "accent": True,
        }

    metrics = [
        {"value": f"{calls:,}", "label": "API CALLS", "accent": False},
        {"value": f"{distinct_providers} on 1 key", "label": "APIS UNIFIED", "accent": False},
        slot3,
    ]

    top_raw = [p for p in (snapshot.get("top_providers") or [])[:5] if isinstance(p, dict)]
    max_share = max((float(p.get("share") or 0.0) for p in top_raw), default=0.0) or 1.0
    providers = [
        {
            "name": str(p.get("display_name") or p.get("provider") or "Provider"),
            "share_pct": f"{round(float(p.get('share') or 0.0) * 100)}%",
            "calls_label": f"{int(p.get('calls') or 0):,}",
            "bar_ratio": max(0.06, min(1.0, float(p.get("share") or 0.0) / max_share)),
        }
        for p in top_raw
    ]

    model: dict[str, Any] = {
        "header": "TREG WRAPPED",
        "display_label": display_label,
        "badge": "ALL TIME",
        "archetype_id": arch_id,
        "accent": accent,
        "archetype_title": arch_title,
        "archetype_tagline": arch_tagline,
        "metrics": metrics,
        "providers": providers,
        "other_providers_count": int(snapshot.get("other_providers_count") or 0),
        "footer": "treg.to/wrapped · One key, every API",
        "hide_spend": hide_spend,
        "anonymous": anonymous,
    }
    if hide_spend:
        model["display_label"] = _strip_dollars(model["display_label"])
        model["archetype_title"] = _strip_dollars(model["archetype_title"])
        model["archetype_tagline"] = _strip_dollars(model["archetype_tagline"])
        for m in model["metrics"]:
            m["value"] = _strip_dollars(m["value"])
            m["label"] = _strip_dollars(m["label"])
        for p in model["providers"]:
            p["name"] = _strip_dollars(p["name"])
    return model


def render_og_png(snapshot: dict[str, Any]) -> bytes:
    """Render a crisp 1200x800 (3:2) Light Editorial Receipt PNG 100% offline with Pillow."""
    model = build_og_render_model(snapshot)
    width, height = 1200, 800
    paper = "#FBFBF8"
    ink = "#10110F"
    grey = "#5E5F5B"
    faint = "#8D8E89"
    hair = "#E4E4DE"
    bar_bg = "#ECECE6"
    accent = model["accent"]

    img = Image.new("RGB", (width, height), paper)
    draw = ImageDraw.Draw(img)

    # Top accent hairline.
    draw.rectangle([(0, 0), (width, 8)], fill=accent)

    # Fonts (self-hosted GeistPixel-400.woff2 with safe system fallbacks).
    f_brand = _load_font("pixel", 22)
    f_label = _load_font("mono", 16)
    f_eyebrow = _load_font("mono", 15)
    f_arch = _load_font("sans", 58)
    f_arch_sm = _load_font("sans", 46)
    f_tag = _load_font("sans", 21)
    f_num = _load_font("pixel", 40)
    f_num_sm = _load_font("pixel", 30)
    f_cap = _load_font("mono", 14)
    f_prov = _load_font("sans", 20)
    f_prov_m = _load_font("mono", 17)
    f_foot_px = _load_font("pixel", 18)
    f_foot = _load_font("mono", 16)

    pad_x = 56
    # Header: treg geometric mark + TREG WRAPPED + display label + ALL TIME pill.
    draw.rounded_rectangle([(pad_x, 42), (pad_x + 34, 76)], radius=8, fill="#000000")
    draw.rounded_rectangle([(pad_x + 7, 49), (pad_x + 16, 58)], radius=2, fill="#FFFFFF")
    draw.rounded_rectangle([(pad_x + 18, 60), (pad_x + 27, 69)], radius=2, fill="#FFFFFF")

    draw.text((pad_x + 48, 47), model["header"], fill=ink, font=f_brand)
    hdr_end = pad_x + 48 + int(draw.textlength(model["header"], font=f_brand)) + 20
    draw.line([(hdr_end, 46), (hdr_end, 72)], fill=hair, width=2)
    disp = _truncate_text(draw, model["display_label"].upper(), f_label, 480)
    draw.text((hdr_end + 18, 50), disp, fill=grey, font=f_label)

    # ALL TIME pill on right.
    badge_w = int(draw.textlength(model["badge"], font=f_eyebrow)) + 28
    bx1 = width - pad_x
    bx0 = bx1 - badge_w
    draw.rounded_rectangle([(bx0, 44), (bx1, 74)], radius=15, outline="#D8D8D1", width=2)
    draw.text((bx0 + 14, 51), model["badge"], fill=grey, font=f_eyebrow)

    # Header hairline.
    draw.line([(pad_x, 102), (width - pad_x, 102)], fill=hair, width=2)

    # Two-column editorial split.
    split_x = 640
    draw.line([(split_x, 102), (split_x, 692)], fill=hair, width=2)

    # Left column: archetype + tagline + 3 metrics.
    draw.text((pad_x, 134), "YOUR ARCHETYPE", fill=grey, font=f_eyebrow)
    arch_font = f_arch if draw.textlength(model["archetype_title"], font=f_arch) <= (split_x - pad_x - 36) else f_arch_sm
    arch_lines = _wrap_lines(draw, model["archetype_title"], arch_font, split_x - pad_x - 36, max_lines=2)
    y = 166
    line_step = 64 if arch_font is f_arch else 52
    for ln in arch_lines:
        draw.text((pad_x, y), ln, fill=ink, font=arch_font)
        y += line_step

    y += 14
    for ln in _wrap_lines(draw, model["archetype_tagline"], f_tag, split_x - pad_x - 36, max_lines=2):
        draw.text((pad_x, y), ln, fill=grey, font=f_tag)
        y += 32

    # Metrics strip (bottom of left column).
    grid_top = 414
    draw.line([(pad_x, grid_top), (split_x - 32, grid_top)], fill=hair, width=2)
    m_list = model["metrics"]
    # Top row: Calls & APIs unified.
    mid_left = pad_x + (split_x - 32 - pad_x) // 2
    col_w = mid_left - pad_x - 16
    draw.line([(mid_left, grid_top), (mid_left, 550)], fill=hair, width=2)
    draw.line([(pad_x, 550), (split_x - 32, 550)], fill=hair, width=2)

    f_m0 = f_num if draw.textlength(m_list[0]["value"], font=f_num) <= col_w else f_num_sm
    draw.text((pad_x, grid_top + 26), m_list[0]["value"], fill=ink, font=f_m0)
    draw.text((pad_x, grid_top + 80), m_list[0]["label"], fill=grey, font=f_cap)

    f_m1 = f_num if draw.textlength(m_list[1]["value"], font=f_num) <= col_w else f_num_sm
    draw.text((mid_left + 24, grid_top + 26), m_list[1]["value"], fill=ink, font=f_m1)
    draw.text((mid_left + 24, grid_top + 80), m_list[1]["label"], fill=grey, font=f_cap)

    # Bottom highlighted metric (subscriptions avoided OR keys consolidated when hide_spend).
    full_w = split_x - 32 - pad_x
    f_m2 = f_num if draw.textlength(m_list[2]["value"], font=f_num) <= full_w else f_num_sm
    draw.text((pad_x, 576), m_list[2]["value"], fill=accent, font=f_m2)
    draw.text((pad_x, 630), m_list[2]["label"], fill=grey, font=f_cap)

    # Right column: Top providers horizontal bars.
    rx = split_x + 40
    rx_end = width - pad_x
    draw.text((rx, 134), "TOP VENDORS", fill=grey, font=f_eyebrow)
    sh_lbl = "SHARE"
    draw.text((rx_end - int(draw.textlength(sh_lbl, font=f_eyebrow)), 134), sh_lbl, fill=grey, font=f_eyebrow)

    py = 186
    providers = model["providers"]
    if providers:
        for prov in providers:
            pname = _truncate_text(draw, prov["name"], f_prov, 260)
            draw.text((rx, py), pname, fill=ink, font=f_prov)
            meta_txt = f"{prov['share_pct']}  ({prov['calls_label']})"
            mw = int(draw.textlength(meta_txt, font=f_prov_m))
            draw.text((rx_end - mw, py + 2), meta_txt, fill=grey, font=f_prov_m)
            bar_y0, bar_y1 = py + 34, py + 44
            bar_total_w = rx_end - rx
            draw.rounded_rectangle([(rx, bar_y0), (rx_end, bar_y1)], radius=5, fill=bar_bg)
            fill_w = max(12, int(bar_total_w * prov["bar_ratio"]))
            draw.rounded_rectangle([(rx, bar_y0), (rx + fill_w, bar_y1)], radius=5, fill=accent)
            draw.line([(rx, py + 66), (rx_end, py + 66)], fill="#ECECE6", width=1)
            py += 86
        if model["other_providers_count"] > 0 and py < 660:
            more_txt = f"+ {model['other_providers_count']} more APIs on the same key"
            draw.text((rx, py), more_txt, fill=faint, font=f_eyebrow)
    else:
        draw.text((rx, py + 12), "Ready for your first API call.", fill=grey, font=f_tag)

    # Footer hairline & bar.
    draw.line([(pad_x, 692), (width - pad_x, 692)], fill=hair, width=2)
    draw.rounded_rectangle([(pad_x, 728), (pad_x + 24, 752)], radius=6, fill="#000000")
    draw.rounded_rectangle([(pad_x + 5, 733), (pad_x + 11, 739)], radius=1, fill="#FFFFFF")
    draw.rounded_rectangle([(pad_x + 13, 741), (pad_x + 19, 747)], radius=1, fill="#FFFFFF")
    foot_parts = model["footer"].split(" · ", 1)
    draw.text((pad_x + 36, 730), foot_parts[0], fill=ink, font=f_foot_px)
    if len(foot_parts) == 2:
        fx = pad_x + 36 + int(draw.textlength(foot_parts[0], font=f_foot_px)) + 12
        draw.text((fx, 732), "· " + foot_parts[1], fill=grey, font=f_foot)

    arch_pill = model["archetype_title"].upper()
    ap_w = int(draw.textlength(arch_pill, font=f_cap)) + 28
    draw.rounded_rectangle([(width - pad_x - ap_w, 726), (width - pad_x, 756)], radius=15, fill=accent)
    draw.text((width - pad_x - ap_w + 14, 733), arch_pill, fill="#FFFFFF", font=f_cap)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def share_og_meta(snapshot: dict[str, Any]) -> tuple[str, str]:
    """Evergreen OG title and description for a shared Wrapped snapshot (no year badge, no em-dash)."""
    display = str(snapshot.get("display_name") or "Treg Builder")
    arch = str((snapshot.get("archetype") or {}).get("title") or "The Polyglot")
    calls = int((snapshot.get("totals") or {}).get("calls") or 0)
    providers = int((snapshot.get("totals") or {}).get("distinct_providers") or 0)
    hide_spend = bool(snapshot.get("hide_spend"))
    savings = snapshot.get("savings") or {}

    title = f"{display} | Treg Wrapped"
    parts = [f"{arch}.", f"{calls:,} API calls across {providers} providers on treg."]
    if not hide_spend and (savings.get("subscriptions_avoided_usd_month") or 0) > 0:
        subs = float(savings["subscriptions_avoided_usd_month"])
        parts.append(f"Avoided ${subs:,.0f}/mo in subscriptions.")
    elif int(savings.get("keys_consolidated") or 0) > 0:
        keys = int(savings["keys_consolidated"])
        parts.append(f"Consolidated {keys} vendor keys on one treg key.")
    return title, " ".join(parts)
