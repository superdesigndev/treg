"""Treg Wrapped: all-time telemetry aggregation, cited savings math, and sanitized public shares.

Aggregates authoritative all-time spend from `LedgerEntry` (`settle`, `topup`, `grant`) alongside
collapsed SQL `GROUP BY` rollups over `CallRecord` and `RunRecord` on a read-only session with an
explicit statement timeout and concurrency gate (never loading raw audit rows into Python).
Public shares are computed strictly server-side from cached or bounded live data, stripped of PII,
private tool/agent names, optional endpoints, and spend-recoverable ratios, and stored in
`ratestore` under opaque 12-character URL-safe tokens.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import statistics
import time
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import Integer, case, cast, extract, func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import client_ip, oauth_providers, ratestore
from ..domain import money as ledger
from ..domain.catalog import store as catalog_store
from ..infra import kv
from ..infra.db import read_session_maker
from ..models import CallRecord, LedgerEntry, Org, RunRecord
from ..timeutil import utcnow_naive

CACHE_NS = "wrapped_cache"
CACHE_TTL_S = 1800  # 30 minutes (bounded per-org L1 LRU + shared KV)
_REPORT_LRU_MAX = 256
_REPORT_KV_PREFIX = "treg:wrapped:report:v2:"

WALL_CACHE_TTL_S = 30
MAX_WALL_RETURN = 100
DEFAULT_WALL_LIMIT = 50

WRAPPED_DB_SLOTS = 2
WRAPPED_DB_WAIT_S = 0.5
WRAPPED_DB_STATEMENT_TIMEOUT_MS = 4000
WRAPPED_DB_DEADLINE_S = 5.0
PUBLIC_READ_DB_SLOTS = 4
PUBLIC_READ_DB_WAIT_S = 0.5
PUBLIC_READ_DB_DEADLINE_S = 3.5
WALL_DB_STATEMENT_TIMEOUT_MS = 3000
_PG_QUERY_CANCELED = "57014"

SHARE_LRU_MAX_ENTRIES = 256
SHARE_CACHE_TTL_S = 60

OG_RENDER_SLOTS = 3
OG_RENDER_WAIT_S = 1.5
OG_LRU_MAX_ENTRIES = 128
OG_LRU_MAX_BYTES = 16 * 1024 * 1024  # 16 MiB bounded byte cache

PAGE_SHARE_RATE_IP_LIMIT = 60
PAGE_SHARE_RATE_GLOBAL_LIMIT = 600
PAGE_SHARE_RATE_WINDOW_S = 60

OG_RATE_IP_LIMIT = 60
OG_RATE_GLOBAL_LIMIT = 600
OG_RATE_WINDOW_S = 60

WALL_RATE_IP_LIMIT = 60
WALL_RATE_GLOBAL_LIMIT = 600
WALL_RATE_WINDOW_S = 60

SHARE_READ_RATE_IP_LIMIT = 120
SHARE_READ_RATE_GLOBAL_LIMIT = 1200
SHARE_READ_RATE_WINDOW_S = 60

SHARE_NS = "wrapped_share"
SHARE_META_NS = "wrapped_share_meta"
SHARE_WALL_KEY = "meta:wall"
SHARE_DEDUPE_KEY = "meta:wall_dedupe"
SHARE_OWNER_PREFIX = "owner:"
_RESERVED_SHARE_KEYS = frozenset({"_wall", "_wall_dedupe"})
SHARE_RATE_NS = "wrapped_share_rate"
SHARE_TTL_S = 400 * 86400
MAX_WALL_ENTRIES = 200
MAX_SHARE_BYTES = 120_000
SHARE_RATE_USER_LIMIT = 30
SHARE_RATE_ORG_LIMIT = 60
SHARE_RATE_GLOBAL_LIMIT = 600
SHARE_RATE_WINDOW_S = 3600

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{12}$")
_PROVIDER_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_EMAIL_RE = re.compile(r"\S+@\S+\.\S+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SPEND_KEY_RE = re.compile(
    r"(spend|cost|usd|micro|topup|grant|price|saving|saved|roi|multiplier)",
    re.I,
)
_HIDE_SPEND_KEEP_KEYS = frozenset({
    "hide_spend",
    "savings",
    "priced_providers_count",
    "unpriced_providers_count",
    "first_vs_peak_multiplier",
})

CUSTOM_TOOL_PROVIDER = "custom-tools"
CUSTOM_TOOL_LABEL = "Custom tools"
CUSTOM_TOOL_ENDPOINT = "custom.tools"
OTHER_AGENT_CLIENT = "other"
OTHER_AGENT_LABEL = "Other client"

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
_PUBLIC_AGENTS: frozenset[str] = frozenset(_AGENT_LABELS.keys())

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


class WrappedBusyError(RuntimeError):
    """Raised when a wrapped DB scan or OG PNG render is saturated or times out."""

    def __init__(self, reason: str, retry_after_s: int = 3) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_s = retry_after_s


class _SingleflightLeaderCancelled(Exception):
    """Internal signal delivered to coalesced waiters when the singleflight leader is cancelled."""


# ---------- Process-local bounded caches, semaphores, and singleflight state ----------

_report_lru: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_report_inflight: dict[tuple[int, str], asyncio.Future[dict[str, Any]]] = {}
_db_gate: tuple[object, asyncio.Semaphore] | None = None
_public_read_gate: tuple[object, asyncio.Semaphore] | None = None
_share_lru: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

_og_lru: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
_og_lru_bytes: int = 0
_og_inflight: dict[tuple[int, str, str], asyncio.Future[tuple[str, bytes]]] = {}
_og_gate: tuple[object, asyncio.Semaphore] | None = None

_wall_cache: tuple[float, list[dict[str, Any]]] | None = None


def reset_caches() -> None:
    """Clear all process-local wrapped caches, singleflight maps, and gates (used between tests)."""
    global _db_gate, _public_read_gate, _og_gate, _og_lru_bytes, _wall_cache
    _report_lru.clear()
    _report_inflight.clear()
    _db_gate = None
    _public_read_gate = None
    _share_lru.clear()
    _og_lru.clear()
    _og_lru_bytes = 0
    _og_inflight.clear()
    _og_gate = None
    _wall_cache = None


def _db_semaphore() -> asyncio.Semaphore:
    global _db_gate
    loop = asyncio.get_running_loop()
    if _db_gate is None or _db_gate[0] is not loop:
        _db_gate = (loop, asyncio.Semaphore(WRAPPED_DB_SLOTS))
    return _db_gate[1]


def _public_read_semaphore() -> asyncio.Semaphore:
    global _public_read_gate
    loop = asyncio.get_running_loop()
    if _public_read_gate is None or _public_read_gate[0] is not loop:
        _public_read_gate = (loop, asyncio.Semaphore(PUBLIC_READ_DB_SLOTS))
    return _public_read_gate[1]


def _og_semaphore() -> asyncio.Semaphore:
    global _og_gate
    loop = asyncio.get_running_loop()
    if _og_gate is None or _og_gate[0] is not loop:
        _og_gate = (loop, asyncio.Semaphore(OG_RENDER_SLOTS))
    return _og_gate[1]


def _share_lru_get(token: str) -> dict[str, Any] | None:
    entry = _share_lru.get(token)
    if entry is None:
        return None
    expires_at, snap = entry
    if expires_at <= time.monotonic():
        _share_lru.pop(token, None)
        return None
    _share_lru.move_to_end(token)
    return copy.deepcopy(snap)


def _share_lru_put(token: str, snap: dict[str, Any], ttl_s: float = SHARE_CACHE_TTL_S) -> None:
    _share_lru[token] = (time.monotonic() + ttl_s, copy.deepcopy(snap))
    _share_lru.move_to_end(token)
    while len(_share_lru) > SHARE_LRU_MAX_ENTRIES:
        _share_lru.popitem(last=False)


def _lru_get_report(key: str) -> dict[str, Any] | None:
    entry = _report_lru.get(key)
    if entry is None:
        return None
    expires_at, value = entry
    if expires_at <= time.monotonic():
        _report_lru.pop(key, None)
        return None
    _report_lru.move_to_end(key)
    return copy.deepcopy(value)


def _lru_put_report(key: str, value: dict[str, Any], ttl_s: float = CACHE_TTL_S) -> None:
    now = time.monotonic()
    _report_lru[key] = (now + ttl_s, copy.deepcopy(value))
    _report_lru.move_to_end(key)
    while len(_report_lru) > _REPORT_LRU_MAX:
        _report_lru.popitem(last=False)


def _og_cache_get(token: str, etag: str) -> bytes | None:
    entry = _og_lru.get(token)
    if entry is None:
        return None
    cached_etag, data = entry
    if cached_etag != etag:
        return None
    _og_lru.move_to_end(token)
    return data


def _og_cache_put(token: str, etag: str, data: bytes) -> None:
    global _og_lru_bytes
    old = _og_lru.pop(token, None)
    if old is not None:
        _og_lru_bytes = max(0, _og_lru_bytes - len(old[1]))
    if len(data) > OG_LRU_MAX_BYTES:
        return
    _og_lru[token] = (etag, data)
    _og_lru_bytes += len(data)
    while len(_og_lru) > OG_LRU_MAX_ENTRIES or _og_lru_bytes > OG_LRU_MAX_BYTES:
        _, evicted = _og_lru.popitem(last=False)
        _og_lru_bytes = max(0, _og_lru_bytes - len(evicted[1]))


def invalidate_share_cache(token: str | None = None) -> None:
    """Drop cached share snapshots, OG PNG bytes for a token (or all), and the short wall cache."""
    global _og_lru_bytes, _wall_cache
    _wall_cache = None
    if token is None:
        _share_lru.clear()
        _og_lru.clear()
        _og_lru_bytes = 0
        return
    _share_lru.pop(token, None)
    old = _og_lru.pop(token, None)
    if old is not None:
        _og_lru_bytes = max(0, _og_lru_bytes - len(old[1]))


async def invalidate_org_cache(org_id: int) -> None:
    """Drop in-process and shared KV report cache entries for an org."""
    prefix = f"org:{org_id}:"
    for key in [k for k in list(_report_lru.keys()) if k.startswith(prefix)]:
        _report_lru.pop(key, None)
    await kv.store().clear_flag(f"{_REPORT_KV_PREFIX}org:{org_id}:team:all")


async def check_public_rate_limit(
    bucket: str,
    ip: str,
    *,
    ip_limit: int,
    global_limit: int,
    window_s: int,
) -> bool:
    """Bounded per-IP + global sliding-window check backed by `infra.kv` (zero DB writes)."""
    store = kv.store()
    if not await store.take(f"treg:wrapped:rl:{bucket}:all", global_limit, window_s):
        return False
    if ip and not client_ip.exempt(ip):
        if not await store.take(f"treg:wrapped:rl:{bucket}:ip:{ip}", ip_limit, window_s):
            return False
    return True


def _is_pg_timeout(exc: BaseException) -> bool:
    return isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) == _PG_QUERY_CANCELED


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


def _public_provider_slugs(
    catalog: catalog_store.Catalog,
    plans: dict[str, dict[str, Any]],
) -> frozenset[str]:
    slugs: set[str] = set(plans.keys())
    for ep in catalog.by_id.values():
        prov = str(ep.get("provider") or "").strip()
        if prov:
            slugs.add(prov)
    return frozenset(slugs)


def _is_public_provider(
    provider: str | None,
    public_slugs: frozenset[str],
) -> bool:
    if not provider or provider == "treg" or provider == CUSTOM_TOOL_PROVIDER:
        return False
    if provider in public_slugs:
        return True
    return oauth_providers.get(provider) is not None


def _provider_display_name(provider: str, plans: dict[str, dict[str, Any]]) -> str:
    if provider == CUSTOM_TOOL_PROVIDER:
        return CUSTOM_TOOL_LABEL
    plan = plans.get(provider)
    if plan and plan.get("display_name"):
        return str(plan["display_name"])
    known = oauth_providers.get(provider)
    if known is not None:
        return known.display_name
    return provider


def _provider_logo(provider: str) -> str | None:
    if provider == CUSTOM_TOOL_PROVIDER or not _PROVIDER_SLUG_RE.fullmatch(provider):
        return None
    if (LOGOS_DIR / f"{provider}.svg").is_file():
        return f"/logos/{provider}.svg"
    return None


def _agent_display_name(client: str) -> str:
    if client in _AGENT_LABELS:
        return _AGENT_LABELS[client]
    if client == OTHER_AGENT_CLIENT:
        return OTHER_AGENT_LABEL
    return client.replace("-", " ").title()


def _clean_single_line(raw: Any, max_len: int) -> str:
    text_val = _CTRL_RE.sub(" ", str(raw or ""))
    text_val = " ".join(text_val.split()).strip()
    return text_val[:max_len]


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


def _cache_key(org_id: int, scope: str, user_email: str | None, window: str = "all") -> str:
    if scope == "me" and user_email:
        digest = hashlib.sha256(user_email.strip().lower().encode("utf-8")).hexdigest()[:16]
        return f"org:{org_id}:me:{digest}:{window}"
    return f"org:{org_id}:team:{window}"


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


async def _fetch_wrapped_raw(
    db: AsyncSession,
    org_id: int,
    *,
    scope: str,
    user_email: str | None,
) -> dict[str, Any]:
    """Execute minimal collapsed read-only SQL aggregates and return plain Python tuples so the DB
    session can be released immediately before any catalog/pricing/JSON post-processing."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(text("SET LOCAL transaction_read_only = on"))
        await db.execute(text(f"SET LOCAL statement_timeout = {int(WRAPPED_DB_STATEMENT_TIMEOUT_MS)}"))
        await db.execute(text("SET LOCAL jit = off"))

    call_where = [CallRecord.org_id == org_id, CallRecord.kind == "call"]
    local_run_where = [CallRecord.org_id == org_id, CallRecord.kind == "local_run"]
    server_run_where = [RunRecord.org_id == org_id]
    if scope == "me" and user_email is not None:
        call_where.append(CallRecord.user_email == user_email)
        local_run_where.append(CallRecord.user_email == user_email)
        server_run_where.append(RunRecord.user_email == user_email)

    # 1. Authoritative all-time spend from LedgerEntry (team scope only).
    ledger_by_kind: dict[str, int] = {}
    if scope == "team":
        ledger_rows = (
            await db.execute(
                select(
                    LedgerEntry.kind,
                    func.coalesce(func.sum(LedgerEntry.amount_micro), 0),
                )
                .where(
                    LedgerEntry.org_id == org_id,
                    LedgerEntry.kind.in_(("settle", "topup", "grant")),
                )
                .group_by(LedgerEntry.kind)
            )
        ).all()
        ledger_by_kind = {str(k): int(v or 0) for k, v in ledger_rows}

    # 2. Collapsed summary + client breakdown in one single CallRecord scan.
    is_routed = or_(
        CallRecord.credential_tier == "routed",
        CallRecord.provider == "treg",
        CallRecord.endpoint_id.like("treg.%"),
    )
    summary_by_client = (
        await db.execute(
            select(
                CallRecord.client.label("client"),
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
            )
            .where(*call_where)
            .group_by(CallRecord.client)
        )
    ).all()

    total_calls = sum(int(r.calls or 0) for r in summary_by_client)

    # 3. Runs: local_run CallRecords (partial index) + server RunRecords.
    local_runs = int(
        (await db.execute(select(func.count()).select_from(CallRecord).where(*local_run_where))).scalar_one() or 0
    )
    server_runs = int(
        (await db.execute(select(func.count()).select_from(RunRecord).where(*server_run_where))).scalar_one() or 0
    )

    # Fast exit for empty teams: skip remaining CallRecord scans entirely.
    if total_calls == 0:
        return {
            "ledger_by_kind": ledger_by_kind,
            "summary_by_client": [],
            "local_runs": local_runs,
            "server_runs": server_runs,
            "first_call_row": None,
            "first_week_providers": 0,
            "ep_prov_rows": [],
            "day_hour_rows": [],
        }

    # 4. Earliest call details (single indexed LIMIT 1 probe).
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
                CallRecord.credential_tier,
            )
            .where(*call_where)
            .order_by(CallRecord.created_at.asc(), CallRecord.id.asc())
            .limit(1)
        )
    ).first()

    # 5. Bounded 7-day index probe for first-week distinct catalog providers.
    first_week_providers = 0
    fc_dt = first_call_row[0] if first_call_row is not None else None
    if fc_dt is not None:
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
                        or_(CallRecord.credential_tier.is_(None), CallRecord.credential_tier != "tool"),
                    )
                )
            ).scalar_one()
            or 0
        )

    # 6. Collapsed provider + endpoint + platform-savings + routed-savings scan (1 scan instead of 4).
    ep_expr = func.coalesce(func.nullif(CallRecord.endpoint_id, ""), CallRecord.tool_name)
    has_ep_id = case(
        ((CallRecord.endpoint_id.is_not(None)) & (CallRecord.endpoint_id != ""), 1),
        else_=0,
    )
    platform_ok = (
        (CallRecord.credential_tier == "platform")
        & CallRecord.provider.is_not(None)
        & (CallRecord.provider != "")
        & (CallRecord.provider != "treg")
        & CallRecord.refused_by.is_(None)
        & or_(
            CallRecord.cost_charged_micro > 0,
            (CallRecord.status_code >= 200) & (CallRecord.status_code < 300),
        )
    )
    routed_ok = (
        is_routed
        & CallRecord.endpoint_id.is_not(None)
        & CallRecord.refused_by.is_(None)
        & (CallRecord.status_code >= 200)
        & (CallRecord.status_code < 400)
    )
    ep_prov_rows = (
        await db.execute(
            select(
                ep_expr.label("ep"),
                CallRecord.provider.label("provider"),
                CallRecord.credential_tier.label("tier"),
                has_ep_id.label("has_ep_id"),
                func.count().label("calls"),
                func.coalesce(func.sum(CallRecord.cost_charged_micro), 0).label("spend_micro"),
                func.coalesce(func.sum(case((platform_ok, 1), else_=0)), 0).label("platform_ok_calls"),
                func.coalesce(
                    func.sum(case((platform_ok, CallRecord.cost_charged_micro), else_=0)), 0
                ).label("platform_ok_spend"),
                func.coalesce(func.sum(case((routed_ok, 1), else_=0)), 0).label("routed_ok_calls"),
                func.coalesce(
                    func.sum(case((routed_ok, CallRecord.cost_charged_micro), else_=0)), 0
                ).label("routed_ok_spend"),
            )
            .where(*call_where)
            .group_by(ep_expr, CallRecord.provider, CallRecord.credential_tier, has_ep_id)
        )
    ).all()

    # 7. Collapsed day + hour rhythm scan (1 scan instead of 2).
    day_col = func.date(CallRecord.created_at)
    hour_col = _hour_expr(dialect, CallRecord.created_at)
    day_hour_rows = (
        await db.execute(
            select(
                day_col.label("d"),
                hour_col.label("hr"),
                func.count().label("calls"),
            )
            .where(*call_where)
            .group_by(day_col, hour_col)
        )
    ).all()

    return {
        "ledger_by_kind": ledger_by_kind,
        "summary_by_client": [tuple(r) for r in summary_by_client],
        "local_runs": local_runs,
        "server_runs": server_runs,
        "first_call_row": tuple(first_call_row) if first_call_row is not None else None,
        "first_week_providers": first_week_providers,
        "ep_prov_rows": [tuple(r) for r in ep_prov_rows],
        "day_hour_rows": [tuple(r) for r in day_hour_rows],
    }


def _assemble_wrapped_payload(
    raw: dict[str, Any],
    *,
    org_name: str,
    org_slug: str,
    scope: str,
) -> dict[str, Any]:
    """Pure Python post-processing after the DB session has already been closed."""
    ledger_by_kind = raw["ledger_by_kind"]
    ledger_settle_micro = max(0, -ledger_by_kind.get("settle", 0))
    ledger_topup_micro = max(0, ledger_by_kind.get("topup", 0))
    ledger_grant_micro = max(0, ledger_by_kind.get("grant", 0))

    total_calls = 0
    call_spend_micro = 0
    min_paid_micro: int | None = None
    max_paid_micro: int | None = None
    total_response_bytes = 0
    first_call_dt: datetime | None = None
    routed_calls = 0
    evaluable_hits = 0
    hit_count = 0
    cached_hits = 0
    own_key_calls = 0
    platform_calls = 0
    caps_triggered = 0
    client_counts: dict[str, int] = {}

    for row in raw["summary_by_client"]:
        (
            raw_client,
            c_raw,
            sp_raw,
            mn_raw,
            mx_raw,
            bytes_raw,
            fc_raw,
            rt_raw,
            eh_raw,
            hc_raw,
            ch_raw,
            ok_raw,
            pl_raw,
            cap_raw,
        ) = row
        c = int(c_raw or 0)
        total_calls += c
        call_spend_micro += max(0, int(sp_raw or 0))
        if mn_raw is not None:
            mn = int(mn_raw)
            min_paid_micro = mn if min_paid_micro is None else min(min_paid_micro, mn)
        if mx_raw is not None:
            mx = int(mx_raw)
            max_paid_micro = mx if max_paid_micro is None else max(max_paid_micro, mx)
        total_response_bytes += int(bytes_raw or 0)
        if fc_raw is not None and (first_call_dt is None or fc_raw < first_call_dt):
            first_call_dt = fc_raw
        routed_calls += int(rt_raw or 0)
        evaluable_hits += int(eh_raw or 0)
        hit_count += int(hc_raw or 0)
        cached_hits += int(ch_raw or 0)
        own_key_calls += int(ok_raw or 0)
        platform_calls += int(pl_raw or 0)
        caps_triggered += int(cap_raw or 0)

        slug = (raw_client or "").strip() or "direct-api"
        client_counts[slug] = client_counts.get(slug, 0) + c

    total_spend_micro = ledger_settle_micro if scope == "team" else call_spend_micro
    direct_calls = max(0, total_calls - routed_calls)
    hit_rate = round(hit_count / evaluable_hits, 4) if evaluable_hits >= 20 else None
    total_runs = int(raw["local_runs"] or 0) + int(raw["server_runs"] or 0)

    plans = load_provider_plans()
    catalog = catalog_store.load()
    public_slugs = _public_provider_slugs(catalog, plans)

    # Fold provider, endpoint, category, platform-savings, and routed-savings from single rollup.
    prov_agg: dict[str, list[Any]] = {}  # slug -> [calls, spend_micro, is_own_tool]
    ep_agg: dict[str, dict[str, Any]] = {}
    cat_agg: dict[str, list[int]] = {}
    platform_prov_agg: dict[str, list[int]] = {}
    routed_ep_agg: dict[str, list[int]] = {}
    talent_calls = 0
    lead_calls = 0
    signal_calls = 0
    research_calls = 0

    for (
        ep_raw,
        prov_raw,
        tier_raw,
        has_ep_id,
        c_raw,
        s_raw,
        plat_c_raw,
        plat_s_raw,
        rout_c_raw,
        rout_s_raw,
    ) in raw["ep_prov_rows"]:
        c = int(c_raw or 0)
        s = max(0, int(s_raw or 0))
        eid = str(ep_raw or "")
        prov = str(prov_raw or "").strip()
        tier = str(tier_raw or "").strip()
        meta = catalog.by_id.get(eid) or {}
        eff_prov = prov or str(meta.get("provider") or "").strip()
        row_own_tool = bool(
            tier == "tool"
            or (not has_ep_id and not meta)
            or (eff_prov != "treg" and not _is_public_provider(eff_prov, public_slugs))
        )

        # Provider totals (excluding routed meta-provider "treg").
        if prov and prov != "treg":
            p_bucket = prov_agg.get(prov)
            if p_bucket is None:
                prov_agg[prov] = [c, s, row_own_tool]
            else:
                p_bucket[0] += c
                p_bucket[1] += s
                p_bucket[2] = bool(p_bucket[2] and row_own_tool)

        # Platform-tier paid/2xx providers for cited savings.
        plat_c = int(plat_c_raw or 0)
        if plat_c > 0 and prov and prov != "treg":
            pb = platform_prov_agg.setdefault(prov, [0, 0])
            pb[0] += plat_c
            pb[1] += max(0, int(plat_s_raw or 0))

        # Routed endpoints for cheapest-first routing savings.
        rout_c = int(rout_c_raw or 0)
        if rout_c > 0 and eid:
            rb = routed_ep_agg.setdefault(eid, [0, 0])
            rb[0] += rout_c
            rb[1] += max(0, int(rout_s_raw or 0))

        # Endpoint & category breakdown.
        if eid:
            cur = ep_agg.get(eid)
            if cur is None:
                cur = {
                    "endpoint_id": eid,
                    "provider": prov or meta.get("provider"),
                    "display_name": str(meta.get("name") or eid),
                    "capability": meta.get("capability"),
                    "calls": 0,
                    "spend_micro": 0,
                    "own_tool": row_own_tool,
                }
                ep_agg[eid] = cur
            else:
                cur["own_tool"] = bool(cur["own_tool"] or row_own_tool)
            cur["calls"] += c
            cur["spend_micro"] += s

            platform = str(meta.get("platform") or "")
            plat_info = catalog.platforms.get(platform) or {}
            category = str(
                plat_info.get("category") or meta.get("domain") or ("Custom Tools" if not meta else "Other")
            )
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

    provider_sorted = sorted(
        ((p, vals[0], vals[1], bool(vals[2])) for p, vals in prov_agg.items()),
        key=lambda row: (-row[1], row[0]),
    )
    distinct_providers = len(provider_sorted)
    total_provider_calls = sum(c for _, c, _, _ in provider_sorted)
    top_providers = [
        {
            "provider": p,
            "display_name": _provider_display_name(p, plans),
            "calls": c,
            "spend_micro": s,
            "share": round(c / total_provider_calls, 4) if total_provider_calls > 0 else 0.0,
            "logo": _provider_logo(p),
            **({"own_tool": True} if is_own else {}),
        }
        for p, c, s, is_own in provider_sorted[:10]
    ]
    tail_providers = provider_sorted[10:]
    other_providers_count = len(tail_providers)
    other_providers_calls = sum(c for _, c, _, _ in tail_providers)
    other_providers_share = (
        round(other_providers_calls / total_provider_calls, 4) if total_provider_calls > 0 else 0.0
    )

    distinct_endpoints = len(ep_agg)
    ep_sorted = sorted(ep_agg.values(), key=lambda r: (-r["calls"], r["endpoint_id"]))
    top_endpoints = [
        {
            "endpoint_id": r["endpoint_id"],
            "provider": r["provider"],
            "display_name": r["display_name"],
            "capability": r["capability"],
            "calls": r["calls"],
            "spend_micro": r["spend_micro"],
            "share": round(r["calls"] / total_calls, 4) if total_calls > 0 else 0.0,
            **({"own_tool": True} if r.get("own_tool") else {}),
        }
        for r in ep_sorted[:10]
    ]
    categories = [
        {
            "category": cat,
            "calls": vals[0],
            "spend_micro": vals[1],
            "share": round(vals[0] / total_calls, 4) if total_calls > 0 else 0.0,
        }
        for cat, vals in sorted(cat_agg.items(), key=lambda kv_pair: (-kv_pair[1][0], kv_pair[0]))
    ]
    agents = [
        {
            "client": slug,
            "display_name": _agent_display_name(slug),
            "calls": c,
            "share": round(c / total_calls, 4) if total_calls > 0 else 0.0,
        }
        for slug, c in sorted(client_counts.items(), key=lambda kv_pair: (-kv_pair[1], kv_pair[0]))
    ]

    # Rhythm from collapsed (day, hour) rows.
    hourly_utc = [0] * 24
    daily_counts: dict[date, int] = {}
    for d_raw, hr_raw, c_raw in raw["day_hour_rows"]:
        c_val = int(c_raw or 0)
        if hr_raw is not None:
            hr = int(hr_raw)
            if 0 <= hr < 24:
                hourly_utc[hr] += c_val
        d_val = _parse_day(d_raw)
        if d_val is not None:
            daily_counts[d_val] = daily_counts.get(d_val, 0) + c_val

    peak_hour_utc = max(range(24), key=lambda h: (hourly_utc[h], -h)) if sum(hourly_utc) > 0 else None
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
        best_day, best_calls = max(daily_counts.items(), key=lambda kv_pair: (kv_pair[1], kv_pair[0]))
        busiest_day: dict[str, Any] | None = {"day": best_day.isoformat(), "calls": best_calls}
    else:
        busiest_day = None
    active_days = len(daily_counts)
    longest_streak_days, streak_end_day = _longest_streak_with_end(list(daily_counts.keys()))

    # Journey & Call #1 origin telemetry.
    first_call_row = raw["first_call_row"]
    first_endpoint: str | None = None
    first_call_payload: dict[str, Any] | None = None
    day_one_calls = 0
    first_week_providers = int(raw["first_week_providers"] or 0)
    days_span = 0
    first_vs_peak_multiplier: float | None = None
    milestones: list[dict[str, Any]] = []

    if first_call_row is not None and total_calls > 0:
        fc_dt: datetime | None = first_call_row[0] or first_call_dt
        fc_ep_col = str(first_call_row[1] or "").strip()
        fc_tool_col = str(first_call_row[2] or "").strip()
        fc_eid = fc_ep_col or fc_tool_col or None
        first_endpoint = fc_eid
        fc_meta = catalog.by_id.get(fc_eid or "") or {}
        fc_prov_raw = str(first_call_row[3] or fc_meta.get("provider") or "").strip()
        fc_prov = fc_prov_raw or None
        fc_tier = str(first_call_row[8] or "").strip() if len(first_call_row) > 8 else ""
        fc_own_tool = bool(
            fc_tier == "tool"
            or (not fc_ep_col and not fc_meta)
            or (fc_prov != "treg" and not _is_public_provider(fc_prov, public_slugs))
        )
        fc_prov_name = (
            _provider_display_name(fc_prov, plans)
            if fc_prov and fc_prov != "treg"
            else ("treg" if fc_prov == "treg" else None)
        )
        fc_logo = _provider_logo(fc_prov) if fc_prov and fc_prov != "treg" and not fc_own_tool else None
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
            **({"own_tool": True} if fc_own_tool else {}),
        }

        if fc_dt is not None:
            first_day = fc_dt.date()
            day_one_calls = int(daily_counts.get(first_day, 0))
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

    # Cited savings math (from collapsed platform_prov_agg & routed_ep_agg).
    itemized: list[dict[str, Any]] = []
    priced_providers_count = 0
    unpriced_providers_count = 0
    subscriptions_avoided = 0.0

    for prov, (c, s) in platform_prov_agg.items():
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

    routing_saved = 0.0
    for eid, (c, s) in routed_ep_agg.items():
        benchmark = _routed_benchmark_usd(catalog, eid)
        if benchmark is None:
            continue
        actual_usd = s / 1_000_000
        routing_saved += max(0.0, benchmark * c - actual_usd)
    routing_cheapest_first_saved_usd = round(routing_saved, 6)

    total_spend_usd = ledger.usd(total_spend_micro)
    avg_call_usd = ledger.usd(round(total_spend_micro / total_calls)) if total_calls > 0 else 0.0
    min_call_usd = ledger.usd(min_paid_micro) if min_paid_micro is not None else 0.0
    max_call_usd = ledger.usd(max_paid_micro) if max_paid_micro is not None else 0.0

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

    return {
        "identity": {
            "org_name": org_name,
            "org_slug": org_slug,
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


async def _compute_org_wrapped_guarded(
    db: AsyncSession | None,
    org_id: int,
    *,
    org_name: str,
    org_slug: str,
    scope: str,
    user_email: str | None,
) -> dict[str, Any]:
    """Acquire the global DB compute gate, fetch raw SQL aggregates on a bounded read-only
    session, release the session immediately, then assemble the report in Python."""
    sem = _db_semaphore()
    try:
        async with asyncio.timeout(WRAPPED_DB_WAIT_S):
            await sem.acquire()
    except TimeoutError as exc:
        raise WrappedBusyError("busy", retry_after_s=3) from exc

    try:
        if db is not None:
            try:
                async with asyncio.timeout(WRAPPED_DB_DEADLINE_S):
                    raw = await _fetch_wrapped_raw(db, org_id, scope=scope, user_email=user_email)
            except TimeoutError as exc:
                raise WrappedBusyError("timeout", retry_after_s=3) from exc
            except DBAPIError as exc:
                if _is_pg_timeout(exc):
                    raise WrappedBusyError("timeout", retry_after_s=3) from exc
                raise
        else:
            async with read_session_maker() as read_db:
                try:
                    async with asyncio.timeout(WRAPPED_DB_DEADLINE_S):
                        raw = await _fetch_wrapped_raw(read_db, org_id, scope=scope, user_email=user_email)
                except TimeoutError as exc:
                    raise WrappedBusyError("timeout", retry_after_s=3) from exc
                except DBAPIError as exc:
                    if _is_pg_timeout(exc):
                        raise WrappedBusyError("timeout", retry_after_s=3) from exc
                    raise
                finally:
                    await read_db.rollback()
    finally:
        sem.release()

    # Session is now closed; perform all catalog/pricing/archetype post-processing in Python.
    return _assemble_wrapped_payload(raw, org_name=org_name, org_slug=org_slug, scope=scope)


async def get_org_wrapped(
    db: AsyncSession | None,
    org: Org,
    *,
    scope: str = "team",
    user_email: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Compute (or return cached) all-time Treg Wrapped telemetry for an org and scope.

    Uses L1 bounded in-process LRU + L2 shared KV (`infra.kv`, Redis when configured) with
    per-org singleflight coalescing and a bounded DB concurrency gate.
    """
    ck = _cache_key(org.id, scope, user_email)
    kv_key = f"{_REPORT_KV_PREFIX}{ck}"

    if use_cache:
        hit = _lru_get_report(ck)
        if hit is not None:
            hit["identity"]["org_name"] = org.name
            hit["identity"]["org_slug"] = org.slug
            return hit
        raw_kv = await kv.store().get_text(kv_key)
        if raw_kv:
            try:
                parsed = json.loads(raw_kv)
                if isinstance(parsed, dict) and parsed.get("identity", {}).get("window") == "all" and "journey" in parsed:
                    parsed["identity"]["org_name"] = org.name
                    parsed["identity"]["org_slug"] = org.slug
                    _lru_put_report(ck, parsed)
                    return copy.deepcopy(parsed)
            except ValueError:
                pass

    loop = asyncio.get_running_loop()
    sf_key = (id(loop), ck)

    for attempt in range(2):
        if attempt > 0 and use_cache:
            hit = _lru_get_report(ck)
            if hit is not None:
                hit["identity"]["org_name"] = org.name
                hit["identity"]["org_slug"] = org.slug
                return hit
        existing = _report_inflight.get(sf_key)
        if existing is not None and use_cache:
            try:
                res = await asyncio.shield(existing)
                out = copy.deepcopy(res)
                out["identity"]["org_name"] = org.name
                out["identity"]["org_slug"] = org.slug
                return out
            except _SingleflightLeaderCancelled:
                if attempt == 0:
                    continue
                raise WrappedBusyError("busy", retry_after_s=2) from None

        fut: asyncio.Future[dict[str, Any]] | None = None
        if use_cache:
            fut = loop.create_future()
            _report_inflight[sf_key] = fut

        try:
            payload = await _compute_org_wrapped_guarded(
                db,
                org.id,
                org_name=org.name,
                org_slug=org.slug,
                scope=scope,
                user_email=user_email,
            )
            if use_cache:
                _lru_put_report(ck, payload)
                try:
                    encoded = json.dumps(payload, separators=(",", ":"))
                    await kv.store().set_text(kv_key, encoded, CACHE_TTL_S)
                except Exception:  # noqa: BLE001 - best-effort L2 cache write
                    pass
            if fut is not None and not fut.done():
                fut.set_result(payload)
            return copy.deepcopy(payload)
        except asyncio.CancelledError:
            if fut is not None and _report_inflight.get(sf_key) is fut:
                _report_inflight.pop(sf_key, None)
            if fut is not None and not fut.done():
                fut.set_exception(_SingleflightLeaderCancelled())
                fut.exception()
            raise
        except Exception as exc:
            if fut is not None and not fut.done():
                fut.set_exception(exc)
                fut.exception()
            raise
        finally:
            if fut is not None and _report_inflight.get(sf_key) is fut:
                _report_inflight.pop(sf_key, None)

    raise WrappedBusyError("busy", retry_after_s=2)


def _sanitize_display_name(raw: str) -> str:
    cleaned = _EMAIL_RE.sub("", str(raw or ""))
    cleaned = _CTRL_RE.sub(" ", cleaned)
    cleaned = re.sub(r"<[^>]*>", " ", cleaned)
    cleaned = re.sub(r"[<>\"'`]+", " ", cleaned)
    cleaned = " ".join(cleaned.split())[:40].strip()
    return cleaned or "Treg Builder"


def _strip_spend_keys(value: Any) -> Any:
    """Defense-in-depth recursive stripper: removes any dict key referencing spend, cost, USD,
    micro-USD, topup, grant, price, savings, saved, ROI, or multiplier while preserving safe
    non-monetary flag/count keys."""
    if isinstance(value, dict):
        return {
            k: _strip_spend_keys(v)
            for k, v in value.items()
            if k in _HIDE_SPEND_KEEP_KEYS or not _SPEND_KEY_RE.search(k)
        }
    if isinstance(value, list):
        return [_strip_spend_keys(v) for v in value]
    return value


def _sanitize_public_providers(
    rows: list[dict[str, Any]],
    *,
    public_slugs: frozenset[str],
    hide_spend: bool,
) -> list[dict[str, Any]]:
    """Bucket any private/own-tool providers under `Custom tools` so internal org tool names,
    hosts, or URLs never appear in a public share, OG image, or Wall row."""
    out: list[dict[str, Any]] = []
    custom_calls = 0
    custom_spend = 0
    custom_share = 0.0

    for row in rows:
        if not isinstance(row, dict):
            continue
        prov = str(row.get("provider") or "").strip()
        is_own = bool(row.get("own_tool")) or (
            prov != CUSTOM_TOOL_PROVIDER and not _is_public_provider(prov, public_slugs)
        )
        calls = int(row.get("calls") or 0)
        spend = int(row.get("spend_micro") or 0)
        share = float(row.get("share") or 0.0)
        if is_own or prov == CUSTOM_TOOL_PROVIDER:
            custom_calls += calls
            custom_spend += spend
            custom_share += share
            continue
        clean: dict[str, Any] = {
            "provider": prov,
            "display_name": _clean_single_line(row.get("display_name") or prov, 40),
            "calls": calls,
            "share": round(share, 4),
            "logo": _provider_logo(prov),
        }
        if not hide_spend and row.get("spend_micro") is not None:
            clean["spend_micro"] = spend
        out.append(clean)

    if custom_calls > 0:
        custom_row: dict[str, Any] = {
            "provider": CUSTOM_TOOL_PROVIDER,
            "display_name": CUSTOM_TOOL_LABEL,
            "calls": custom_calls,
            "share": round(custom_share, 4),
            "logo": None,
        }
        if not hide_spend:
            custom_row["spend_micro"] = custom_spend
        out.append(custom_row)

    out.sort(key=lambda r: (-int(r["calls"]), str(r["provider"])))
    return out[:10]


def _sanitize_public_endpoints(
    rows: list[dict[str, Any]],
    *,
    public_slugs: frozenset[str],
    hide_spend: bool,
) -> list[dict[str, Any]]:
    """Bucket any private/own-tool endpoints under `Custom tools`."""
    out: list[dict[str, Any]] = []
    custom_calls = 0
    custom_spend = 0
    custom_share = 0.0

    for row in rows:
        if not isinstance(row, dict):
            continue
        prov = str(row.get("provider") or "").strip()
        eid = str(row.get("endpoint_id") or "").strip()
        is_own = bool(row.get("own_tool")) or (
            prov != "treg" and prov != CUSTOM_TOOL_PROVIDER and not _is_public_provider(prov, public_slugs)
        )
        calls = int(row.get("calls") or 0)
        spend = int(row.get("spend_micro") or 0)
        share = float(row.get("share") or 0.0)
        if is_own or prov == CUSTOM_TOOL_PROVIDER or eid == CUSTOM_TOOL_ENDPOINT:
            custom_calls += calls
            custom_spend += spend
            custom_share += share
            continue
        clean: dict[str, Any] = {
            "endpoint_id": _clean_single_line(eid, 80),
            "provider": prov or None,
            "display_name": _clean_single_line(row.get("display_name") or eid, 60),
            "capability": row.get("capability"),
            "calls": calls,
            "share": round(share, 4),
        }
        if not hide_spend and row.get("spend_micro") is not None:
            clean["spend_micro"] = spend
        out.append(clean)

    if custom_calls > 0:
        custom_ep: dict[str, Any] = {
            "endpoint_id": CUSTOM_TOOL_ENDPOINT,
            "provider": CUSTOM_TOOL_PROVIDER,
            "display_name": CUSTOM_TOOL_LABEL,
            "capability": None,
            "calls": custom_calls,
            "share": round(custom_share, 4),
        }
        if not hide_spend:
            custom_ep["spend_micro"] = custom_spend
        out.append(custom_ep)

    out.sort(key=lambda r: (-int(r["calls"]), str(r["endpoint_id"])))
    return out[:10]


def _sanitize_public_agents(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip any private/custom agent runtime names, folding non-allowlisted clients into
    `Other client` so internal agent names never leak."""
    merged: dict[str, list[Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_slug = str(row.get("client") or "").strip()
        calls = int(row.get("calls") or 0)
        share = float(row.get("share") or 0.0)
        if raw_slug in _PUBLIC_AGENTS:
            slug = raw_slug
            label = _AGENT_LABELS[slug]
        else:
            slug = OTHER_AGENT_CLIENT
            label = OTHER_AGENT_LABEL
        bucket = merged.get(slug)
        if bucket is None:
            merged[slug] = [label, calls, share]
        else:
            bucket[1] += calls
            bucket[2] += share
    out = [
        {
            "client": slug,
            "display_name": vals[0],
            "calls": vals[1],
            "share": round(vals[2], 4),
        }
        for slug, vals in merged.items()
    ]
    out.sort(key=lambda r: (-int(r["calls"]), str(r["client"])))
    return out


def _sanitize_public_journey(
    journey_src: Any,
    *,
    public_slugs: frozenset[str],
    hide_spend: bool,
    hide_top_endpoints: bool,
) -> dict[str, Any] | None:
    if not isinstance(journey_src, dict):
        return None
    out = dict(journey_src)
    fc_raw = journey_src.get("first_call")
    fc_was_own = False
    fc_prov_clean: str | None = None
    fc_prov_name_clean: str | None = None

    if isinstance(fc_raw, dict):
        fc = dict(fc_raw)
        prov = str(fc.get("provider") or "").strip()
        fc_was_own = bool(fc.get("own_tool")) or (
            prov != "treg" and prov != CUSTOM_TOOL_PROVIDER and not _is_public_provider(prov, public_slugs)
        )
        fc.pop("own_tool", None)

        # Redact private/own-tool names in first_call.
        if fc_was_own:
            fc["provider"] = CUSTOM_TOOL_PROVIDER
            fc["provider_name"] = CUSTOM_TOOL_LABEL
            fc["logo"] = None
            fc["endpoint_id"] = CUSTOM_TOOL_ENDPOINT
            fc["display_name"] = CUSTOM_TOOL_LABEL
        else:
            fc["provider"] = prov or None
            fc["provider_name"] = (
                _clean_single_line(fc.get("provider_name") or prov, 40) if prov else None
            )
            fc["logo"] = _provider_logo(prov) if prov and prov != "treg" else None
            if fc.get("endpoint_id") is not None:
                fc["endpoint_id"] = _clean_single_line(fc.get("endpoint_id"), 80)
            if fc.get("display_name") is not None:
                fc["display_name"] = _clean_single_line(fc.get("display_name"), 60)

        fc_prov_clean = fc.get("provider")
        fc_prov_name_clean = fc.get("provider_name")

        # Strip private/custom agent names from first_call.
        fc_client = str(fc.get("client") or "").strip()
        if fc_client in _PUBLIC_AGENTS:
            fc["client"] = fc_client
            fc["client_display_name"] = _AGENT_LABELS[fc_client]
        else:
            fc["client"] = None
            fc["client_display_name"] = None

        # Strip endpoint identity completely when hide_top_endpoints is enabled.
        if hide_top_endpoints:
            fc.pop("endpoint_id", None)
            fc.pop("display_name", None)

        if hide_spend:
            fc = _strip_spend_keys(fc)

        out["first_call"] = fc

    # Scrub milestones (never leak private tool names or hidden endpoint names).
    ms_raw = journey_src.get("milestones")
    if isinstance(ms_raw, list):
        clean_ms: list[dict[str, Any]] = []
        for item in ms_raw[:4]:
            if not isinstance(item, dict):
                continue
            m = {
                "kind": _clean_single_line(item.get("kind"), 24),
                "label": _clean_single_line(item.get("label"), 24),
                "date_iso": _clean_single_line(item.get("date_iso"), 16),
                "value": _clean_single_line(item.get("value"), 40),
                "detail": _clean_single_line(item.get("detail"), 60),
            }
            if m["kind"] == "first_call":
                if fc_was_own:
                    m["value"] = CUSTOM_TOOL_LABEL
                elif hide_top_endpoints:
                    m["value"] = fc_prov_name_clean or (fc_prov_clean or "Call #1")
            clean_ms.append(m)
        out["milestones"] = clean_ms

    if hide_spend:
        out = _strip_spend_keys(out)
    return out


def sanitize_public_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Defense-in-depth read-side sanitizer applied on public GET, OG meta, and OG PNG reads so
    even snapshots persisted before stricter rules are guaranteed clean."""
    hide_spend = bool(snapshot.get("hide_spend"))
    hide_top_endpoints = bool(snapshot.get("hide_top_endpoints"))
    anonymous = bool(snapshot.get("anonymous"))
    plans = load_provider_plans()
    catalog = catalog_store.load()
    public_slugs = _public_provider_slugs(catalog, plans)

    out = copy.deepcopy(snapshot)
    display_name = "Anonymous Builder" if anonymous else _sanitize_display_name(
        str(out.get("display_name") or (out.get("identity") or {}).get("display_name") or "")
    )
    out["display_name"] = display_name
    out["hide_spend"] = hide_spend
    out["hide_top_endpoints"] = hide_top_endpoints
    out["anonymous"] = anonymous

    ident = dict(out.get("identity") or {})
    ident["display_name"] = display_name
    ident["org_name"] = display_name
    ident.pop("org_slug", None)
    ident.pop("org_id", None)
    ident.pop("user_email", None)

    out["top_providers"] = _sanitize_public_providers(
        list(out.get("top_providers") or []),
        public_slugs=public_slugs,
        hide_spend=hide_spend,
    )
    out["agents"] = _sanitize_public_agents(list(out.get("agents") or []))

    # Always remove top_tools if present; remove top_endpoints & first_endpoint when hidden.
    out.pop("top_tools", None)
    if hide_top_endpoints:
        out.pop("top_endpoints", None)
        ident.pop("first_endpoint", None)
    else:
        out["top_endpoints"] = _sanitize_public_endpoints(
            list(out.get("top_endpoints") or []),
            public_slugs=public_slugs,
            hide_spend=hide_spend,
        )
        # Ensure identity.first_endpoint does not expose a private own-tool name.
        fc_dict = (out.get("journey") or {}).get("first_call") if isinstance(out.get("journey"), dict) else None
        fc_prov = str((fc_dict or {}).get("provider") or "").strip()
        fc_own = bool((fc_dict or {}).get("own_tool")) or (
            fc_prov and fc_prov != "treg" and fc_prov != CUSTOM_TOOL_PROVIDER
            and not _is_public_provider(fc_prov, public_slugs)
        )
        fe = str(ident.get("first_endpoint") or "").strip()
        if fe:
            if fc_own or (fe not in catalog.by_id and not _is_public_provider(fe.split(".", 1)[0], public_slugs)):
                ident["first_endpoint"] = CUSTOM_TOOL_ENDPOINT
            else:
                ident["first_endpoint"] = _clean_single_line(fe, 80)

    out["identity"] = ident

    if isinstance(out.get("journey"), dict):
        out["journey"] = _sanitize_public_journey(
            out["journey"],
            public_slugs=public_slugs,
            hide_spend=hide_spend,
            hide_top_endpoints=hide_top_endpoints,
        )

    # Sanitize savings itemized list against private providers and spend-inference leaks.
    savings = dict(out.get("savings") or {})
    if hide_spend:
        # Remove all itemized provider slugs and plan flags so subscriptions_avoided_usd_month
        # cannot be reconstructed by joining against public provider_plans.json.
        savings["itemized"] = []
        savings = _strip_spend_keys(savings)
    elif isinstance(savings.get("itemized"), list):
        clean_items: list[dict[str, Any]] = []
        for row in savings["itemized"]:
            if not isinstance(row, dict):
                continue
            prov = str(row.get("provider") or "").strip()
            if not _is_public_provider(prov, public_slugs):
                continue
            item = dict(row)
            item["display_name"] = _clean_single_line(item.get("display_name") or prov, 40)
            clean_items.append(item)
        savings["itemized"] = clean_items
    out["savings"] = savings

    if hide_spend:
        out = _strip_spend_keys(out)
    return out


def sanitize_share_snapshot(
    report: dict[str, Any],
    *,
    token: str,
    hide_spend: bool,
    anonymous: bool,
    show_on_wall: bool,
    hide_top_endpoints: bool = False,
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
        "first_endpoint": None if hide_top_endpoints else ident.get("first_endpoint"),
        "has_activity": bool(ident.get("has_activity")),
    }

    snapshot: dict[str, Any] = {
        "v": 1,
        "token": token,
        "created_at": _format_iso_utc(utcnow_naive()),
        "display_name": display_name,
        "anonymous": bool(anonymous),
        "hide_spend": bool(hide_spend),
        "hide_top_endpoints": bool(hide_top_endpoints),
        "show_on_wall": bool(show_on_wall),
        "identity": public_identity,
        "totals": dict(report["totals"]),
        "top_providers": [dict(row) for row in report["top_providers"]],
        "other_providers_count": int(report.get("other_providers_count") or 0),
        "other_providers_calls": int(report.get("other_providers_calls") or 0),
        "other_providers_share": float(report.get("other_providers_share") or 0.0),
        "top_endpoints": [] if hide_top_endpoints else [dict(row) for row in report["top_endpoints"]],
        "categories": [dict(row) for row in report["categories"]],
        "agents": [dict(a) for a in report["agents"]],
        "rhythm": dict(report["rhythm"]),
        "routing": dict(report["routing"]),
        "savings": {
            **dict(report["savings"]),
            "itemized": [dict(row) for row in (report["savings"].get("itemized") or ())],
        },
        "archetype": dict(report["archetype"]),
    }
    if isinstance(report.get("journey"), dict):
        snapshot["journey"] = copy.deepcopy(report["journey"])

    snapshot = sanitize_public_snapshot(snapshot)

    encoded = json.dumps(snapshot, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_SHARE_BYTES:
        raise WrappedError("wrapped snapshot exceeds maximum size")
    return snapshot


def _wall_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Compact public row for `/wrapped/wall.json` (zero emails, zero org IDs, zero private names,
    zero hidden spend or savings ratios)."""
    clean = sanitize_public_snapshot(snapshot)
    hide_spend = bool(clean.get("hide_spend"))
    row: dict[str, Any] = {
        "token": clean["token"],
        "created_at": clean["created_at"],
        "display_name": clean["display_name"],
        "scope": clean["identity"]["scope"],
        "anonymous": bool(clean.get("anonymous")),
        "hide_spend": hide_spend,
        "calls": int(clean["totals"].get("calls") or 0),
        "distinct_providers": int(clean["totals"].get("distinct_providers") or 0),
        "archetype": {
            "id": clean["archetype"]["id"],
            "title": clean["archetype"]["title"],
        },
        "top_providers": [
            {
                "provider": p["provider"],
                "display_name": p["display_name"],
                "share": p["share"],
                "logo": p.get("logo"),
            }
            for p in (clean.get("top_providers") or [])[:3]
        ],
        "keys_consolidated": int(clean["savings"].get("keys_consolidated") or 0),
        "priced_providers_count": int(clean["savings"].get("priced_providers_count") or 0),
    }
    if not hide_spend:
        row["savings_pct"] = clean["savings"].get("savings_pct")
        row["total_spend_usd"] = clean["totals"].get("total_spend_usd")
        row["subscriptions_avoided_usd_month"] = clean["savings"].get("subscriptions_avoided_usd_month")
    return row


async def create_share(
    db: AsyncSession,
    org: Org,
    *,
    scope: str,
    user_email: str,
    user_id: int | None = None,
    hide_spend: bool,
    anonymous: bool,
    show_on_wall: bool,
    hide_top_endpoints: bool = False,
) -> dict[str, Any]:
    """Freeze a sanitized snapshot from cached (or bounded live) telemetry in `ratestore`, and
    optionally add it to the public Wrapped Wall (deduplicated per org and scope)."""
    # Reuse the cached org report instead of rescanning full call history on every share click.
    report = await get_org_wrapped(None, org, scope=scope, user_email=user_email, use_cache=True)

    token = secrets.token_urlsafe(9)
    while token in _RESERVED_SHARE_KEYS or await ratestore.kv_get(db, SHARE_NS, token) is not None:
        token = secrets.token_urlsafe(9)

    snapshot = sanitize_share_snapshot(
        report,
        token=token,
        hide_spend=hide_spend,
        anonymous=anonymous,
        show_on_wall=show_on_wall,
        hide_top_endpoints=hide_top_endpoints,
    )
    await ratestore.kv_put(db, SHARE_NS, token, snapshot, ttl_s=SHARE_TTL_S)
    await ratestore.kv_put(
        db,
        SHARE_META_NS,
        f"{SHARE_OWNER_PREFIX}{token}",
        {"org_id": org.id, "user_id": user_id, "scope": scope},
        ttl_s=SHARE_TTL_S,
    )

    prev_token: str | None = None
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

    invalidate_share_cache(token)
    if prev_token:
        invalidate_share_cache(prev_token)
    return snapshot


async def get_share_owner(db: AsyncSession, token: str) -> dict[str, Any] | None:
    if not TOKEN_RE.fullmatch(token or "") or token in _RESERVED_SHARE_KEYS:
        return None
    meta = await ratestore.kv_get(db, SHARE_META_NS, f"{SHARE_OWNER_PREFIX}{token}")
    return meta if isinstance(meta, dict) else None


async def revoke_share(db: AsyncSession, token: str) -> bool:
    """Delete a stored share snapshot, remove it from the public Wall and dedupe map, and clear
    cached OG PNG bytes and wall responses."""
    if not TOKEN_RE.fullmatch(token or "") or token in _RESERVED_SHARE_KEYS:
        return False
    removed = await ratestore.kv_pop(db, SHARE_NS, token)
    await ratestore.kv_pop(db, SHARE_META_NS, f"{SHARE_OWNER_PREFIX}{token}")

    wall_doc = await ratestore.kv_get(db, SHARE_META_NS, SHARE_WALL_KEY)
    if isinstance(wall_doc, dict) and isinstance(wall_doc.get("rows"), list):
        old_rows = wall_doc["rows"]
        new_rows = [r for r in old_rows if isinstance(r, dict) and r.get("token") != token]
        if len(new_rows) != len(old_rows):
            await ratestore.kv_put(db, SHARE_META_NS, SHARE_WALL_KEY, {"rows": new_rows}, ttl_s=SHARE_TTL_S)

    dedupe_map = await ratestore.kv_get(db, SHARE_META_NS, SHARE_DEDUPE_KEY)
    if isinstance(dedupe_map, dict):
        pruned = {k: v for k, v in dedupe_map.items() if v != token}
        if len(pruned) != len(dedupe_map):
            await ratestore.kv_put(db, SHARE_META_NS, SHARE_DEDUPE_KEY, pruned, ttl_s=SHARE_TTL_S)

    invalidate_share_cache(token)
    return removed is not None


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
    return sanitize_public_snapshot(found)


async def get_share_readonly(token: str) -> dict[str, Any] | None:
    """Validate token format first, serve from bounded L1 TTL cache when warm, otherwise fetch on
    a semaphore-gated, read-only session with statement timeout and release the DB connection."""
    if not TOKEN_RE.fullmatch(token or "") or token in _RESERVED_SHARE_KEYS:
        return None
    cached = _share_lru_get(token)
    if cached is not None:
        return cached

    sem = _public_read_semaphore()
    try:
        async with asyncio.timeout(PUBLIC_READ_DB_WAIT_S):
            await sem.acquire()
    except TimeoutError as exc:
        raise WrappedBusyError("busy", retry_after_s=2) from exc

    try:
        async with read_session_maker() as db:
            try:
                async with asyncio.timeout(PUBLIC_READ_DB_DEADLINE_S):
                    if db.get_bind().dialect.name == "postgresql":
                        await db.execute(text("SET LOCAL transaction_read_only = on"))
                        await db.execute(text(f"SET LOCAL statement_timeout = '{int(WALL_DB_STATEMENT_TIMEOUT_MS)}ms'"))
                    found = await get_share(db, token)
            except TimeoutError as exc:
                raise WrappedBusyError("timeout", retry_after_s=2) from exc
            except DBAPIError as exc:
                if _is_pg_timeout(exc):
                    raise WrappedBusyError("timeout", retry_after_s=2) from exc
                raise
            finally:
                await db.rollback()
    finally:
        sem.release()

    if found is not None:
        _share_lru_put(token, found)
        return copy.deepcopy(found)
    return None


def _sanitize_wall_row(row: dict[str, Any], *, public_slugs: frozenset[str] | None = None) -> dict[str, Any]:
    if public_slugs is None:
        public_slugs = _public_provider_slugs(catalog_store.load(), load_provider_plans())
    hide_spend = bool(row.get("hide_spend"))
    arch = row.get("archetype") if isinstance(row.get("archetype"), dict) else {}
    safe_providers: list[dict[str, Any]] = []
    seen_custom = False
    for p in (row.get("top_providers") or [])[:3]:
        if not isinstance(p, dict):
            continue
        prov = str(p.get("provider") or "").strip()
        if prov == CUSTOM_TOOL_PROVIDER or not _is_public_provider(prov, public_slugs):
            if not seen_custom:
                seen_custom = True
                safe_providers.append(
                    {
                        "provider": CUSTOM_TOOL_PROVIDER,
                        "display_name": CUSTOM_TOOL_LABEL,
                        "share": float(p.get("share") or 0.0),
                        "logo": None,
                    }
                )
            continue
        safe_providers.append(
            {
                "provider": prov,
                "display_name": _clean_single_line(p.get("display_name") or prov, 40),
                "share": float(p.get("share") or 0.0),
                "logo": _provider_logo(prov),
            }
        )

    out: dict[str, Any] = {
        "token": str(row.get("token") or ""),
        "created_at": row.get("created_at"),
        "display_name": "Anonymous Builder" if row.get("anonymous") else _sanitize_display_name(
            str(row.get("display_name") or "")
        ),
        "scope": str(row.get("scope") or "team"),
        "anonymous": bool(row.get("anonymous")),
        "hide_spend": hide_spend,
        "calls": int(row.get("calls") or 0),
        "distinct_providers": int(row.get("distinct_providers") or 0),
        "archetype": {
            "id": _clean_single_line(arch.get("id") or "polyglot", 32),
            "title": _clean_single_line(arch.get("title") or "The Polyglot", 50),
        },
        "top_providers": safe_providers,
        "keys_consolidated": int(row.get("keys_consolidated") or 0),
        "priced_providers_count": int(row.get("priced_providers_count") or 0),
    }
    if not hide_spend:
        if row.get("savings_pct") is not None:
            out["savings_pct"] = float(row["savings_pct"])
        if row.get("total_spend_usd") is not None:
            out["total_spend_usd"] = float(row["total_spend_usd"])
        if row.get("subscriptions_avoided_usd_month") is not None:
            out["subscriptions_avoided_usd_month"] = float(row["subscriptions_avoided_usd_month"])
    return out


def _sort_wall_rows(rows: list[dict[str, Any]], sort: str, limit: int) -> list[dict[str, Any]]:
    mode = sort if sort in WALL_SORTS else "newest"
    cap = max(1, min(MAX_WALL_RETURN, int(limit)))
    if mode == "saved":
        visible = [
            r for r in rows
            if not r["hide_spend"] and isinstance(r.get("subscriptions_avoided_usd_month"), (int, float))
        ]
        hidden = [
            r for r in rows
            if r["hide_spend"] or not isinstance(r.get("subscriptions_avoided_usd_month"), (int, float))
        ]
        visible.sort(key=lambda r: (-float(r["subscriptions_avoided_usd_month"]), -int(r["calls"]), str(r["token"])))
        # Hidden-spend rows never sort by spend or savings; deterministic non-spend order only.
        hidden.sort(key=lambda r: (-int(r["calls"]), str(r["token"])))
        return (visible + hidden)[:cap]
    if mode == "apis":
        return sorted(rows, key=lambda r: (-int(r["distinct_providers"]), -int(r["calls"]), str(r["token"])))[:cap]
    return rows[:cap]


async def get_wall(
    db: AsyncSession | None,
    sort: str = "newest",
    *,
    limit: int = DEFAULT_WALL_LIMIT,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Return privacy-sanitized public Wrapped Wall entries sorted by newest, saved, or apis,
    using a short TTL cache and bounded read-only session."""
    global _wall_cache
    now = time.monotonic()
    if use_cache and _wall_cache is not None and _wall_cache[0] > now:
        return _sort_wall_rows(copy.deepcopy(_wall_cache[1]), sort, limit)

    if db is not None:
        # Never mutate transaction mode on an externally supplied session.
        doc = await ratestore.kv_get(db, SHARE_META_NS, SHARE_WALL_KEY)
    else:
        sem = _public_read_semaphore()
        try:
            async with asyncio.timeout(PUBLIC_READ_DB_WAIT_S):
                await sem.acquire()
        except TimeoutError as exc:
            raise WrappedBusyError("busy", retry_after_s=2) from exc
        try:
            async with read_session_maker() as read_db:
                try:
                    async with asyncio.timeout(PUBLIC_READ_DB_DEADLINE_S):
                        if read_db.get_bind().dialect.name == "postgresql":
                            await read_db.execute(text("SET LOCAL transaction_read_only = on"))
                            await read_db.execute(
                                text(f"SET LOCAL statement_timeout = '{int(WALL_DB_STATEMENT_TIMEOUT_MS)}ms'")
                            )
                        doc = await ratestore.kv_get(read_db, SHARE_META_NS, SHARE_WALL_KEY)
                except TimeoutError as exc:
                    raise WrappedBusyError("timeout", retry_after_s=2) from exc
                except DBAPIError as exc:
                    if _is_pg_timeout(exc):
                        raise WrappedBusyError("timeout", retry_after_s=2) from exc
                    raise
                finally:
                    await read_db.rollback()
        finally:
            sem.release()

    raw_rows = list((doc or {}).get("rows") or [])
    public_slugs = _public_provider_slugs(catalog_store.load(), load_provider_plans())
    rows = [
        _sanitize_wall_row(r, public_slugs=public_slugs)
        for r in raw_rows
        if isinstance(r, dict) and TOKEN_RE.fullmatch(str(r.get("token") or ""))
    ]
    if use_cache:
        _wall_cache = (time.monotonic() + WALL_CACHE_TTL_S, copy.deepcopy(rows))
    return _sort_wall_rows(rows, sort, limit)


async def wall_rank_for(db: AsyncSession, token: str, *, hide_spend: bool) -> dict[str, Any] | None:
    """Compute public wall rank for a just-shared token without exposing any other org's identity."""
    rows = await get_wall(db, sort="newest", limit=MAX_WALL_RETURN, use_cache=False)
    if not rows:
        return None
    apis_sorted = sorted(rows, key=lambda r: (-int(r["distinct_providers"]), -int(r["calls"]), str(r["token"])))
    apis_rank = next((idx + 1 for idx, r in enumerate(apis_sorted) if r["token"] == token), None)
    if apis_rank is None:
        return None
    rank: dict[str, Any] = {"apis_rank": apis_rank, "wall_total": len(rows)}
    if not hide_spend:
        saved_sorted = [
            r for r in _sort_wall_rows(rows, "saved", MAX_WALL_RETURN)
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


def snapshot_etag(snapshot: dict[str, Any]) -> str:
    """Compute a deterministic strong ETag from a sanitized share snapshot."""
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    return f'"{digest}"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.strip()
    for part in if_none_match.split(","):
        cand = part.strip()
        if cand == "*":
            return True
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == target:
            return True
    return False


def build_og_render_model(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly sanitized, bounded, privacy-safe render model for `GET /wrapped/og/{token}.png`."""
    clean = sanitize_public_snapshot(snapshot)
    hide_spend = bool(clean.get("hide_spend"))
    anonymous = bool(clean.get("anonymous"))
    display_label = "Anonymous Builder" if anonymous else _sanitize_display_name(
        str(clean.get("display_name") or (clean.get("identity") or {}).get("display_name") or "Treg Builder")
    )
    arch = clean.get("archetype") if isinstance(clean.get("archetype"), dict) else {}
    arch_id = str(arch.get("id") or "polyglot")
    if arch_id not in ARCHETYPE_ACCENTS:
        arch_id = "polyglot"
    accent = ARCHETYPE_ACCENTS[arch_id]
    arch_title = _clean_single_line(arch.get("title") or "The Polyglot", 50)
    arch_tagline = _clean_single_line(arch.get("tagline") or "One key, every API, pay per call.", 140)

    totals = clean.get("totals") or {}
    savings = clean.get("savings") or {}
    routing = clean.get("routing") or {}
    calls = max(0, int(totals.get("calls") or 0))
    distinct_providers = max(0, int(totals.get("distinct_providers") or 0))
    keys_consolidated = max(0, int(savings.get("keys_consolidated") or 0))
    routed_calls = max(0, int(routing.get("routed_calls") or 0))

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

    top_raw = [p for p in (clean.get("top_providers") or [])[:5] if isinstance(p, dict)]
    max_share = max((float(p.get("share") or 0.0) for p in top_raw), default=0.0) or 1.0
    providers = [
        {
            "name": _clean_single_line(p.get("display_name") or p.get("provider") or "Provider", 40),
            "share_pct": f"{round(float(p.get('share') or 0.0) * 100)}%",
            "calls_label": f"{max(0, int(p.get('calls') or 0)):,}",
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
        "other_providers_count": max(0, int(clean.get("other_providers_count") or 0)),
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

    full_w = split_x - 32 - pad_x
    f_m2 = f_num if draw.textlength(m_list[2]["value"], font=f_num) <= full_w else f_num_sm
    draw.text((pad_x, 576), m_list[2]["value"], fill=accent, font=f_m2)
    draw.text((pad_x, 630), m_list[2]["label"], fill=grey, font=f_cap)

    # Right column: Top providers horizontal bars (call-count share only).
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


async def get_or_render_og_png(token: str, snapshot: dict[str, Any]) -> tuple[str, bytes]:
    """Return `(etag, png_bytes)` using bounded LRU byte caching, per-token singleflight
    coalescing, a global concurrency semaphore, and off-loop `asyncio.to_thread` rendering."""
    clean = sanitize_public_snapshot(snapshot)
    etag = snapshot_etag(clean)
    cached = _og_cache_get(token, etag)
    if cached is not None:
        return etag, cached

    loop = asyncio.get_running_loop()
    sf_key = (id(loop), token, etag)

    for attempt in range(2):
        if attempt > 0:
            cached = _og_cache_get(token, etag)
            if cached is not None:
                return etag, cached
        existing = _og_inflight.get(sf_key)
        if existing is not None:
            try:
                return await asyncio.shield(existing)
            except _SingleflightLeaderCancelled:
                if attempt == 0:
                    continue
                raise WrappedBusyError("og_busy", retry_after_s=2) from None

        fut: asyncio.Future[tuple[str, bytes]] = loop.create_future()
        _og_inflight[sf_key] = fut
        try:
            sem = _og_semaphore()
            try:
                async with asyncio.timeout(OG_RENDER_WAIT_S):
                    await sem.acquire()
            except TimeoutError as exc:
                raise WrappedBusyError("og_busy", retry_after_s=2) from exc
            try:
                png = await asyncio.to_thread(render_og_png, clean)
            finally:
                sem.release()
            _og_cache_put(token, etag, png)
            res = (etag, png)
            if not fut.done():
                fut.set_result(res)
            return res
        except asyncio.CancelledError:
            if _og_inflight.get(sf_key) is fut:
                _og_inflight.pop(sf_key, None)
            if not fut.done():
                fut.set_exception(_SingleflightLeaderCancelled())
                fut.exception()
            raise
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()
            raise
        finally:
            if _og_inflight.get(sf_key) is fut:
                _og_inflight.pop(sf_key, None)

    raise WrappedBusyError("og_busy", retry_after_s=2)


def share_og_meta(snapshot: dict[str, Any]) -> tuple[str, str]:
    """Evergreen OG title and description for a shared Wrapped snapshot (no year badge, no dashes,
    no private tool/agent names, no hidden spend or savings %)."""
    clean = sanitize_public_snapshot(snapshot)
    display = _clean_single_line(clean.get("display_name") or "Treg Builder", 40)
    arch = _clean_single_line((clean.get("archetype") or {}).get("title") or "The Polyglot", 50)
    calls = max(0, int((clean.get("totals") or {}).get("calls") or 0))
    providers = max(0, int((clean.get("totals") or {}).get("distinct_providers") or 0))
    hide_spend = bool(clean.get("hide_spend"))
    savings = clean.get("savings") or {}

    title = f"{display} | Treg Wrapped"
    parts = [f"{arch}.", f"{calls:,} API calls across {providers} providers on treg."]
    if not hide_spend and (savings.get("subscriptions_avoided_usd_month") or 0) > 0:
        subs = float(savings["subscriptions_avoided_usd_month"])
        parts.append(f"Avoided ${subs:,.0f}/mo in subscriptions.")
    elif int(savings.get("keys_consolidated") or 0) > 0:
        keys = int(savings["keys_consolidated"])
        parts.append(f"Consolidated {keys} vendor keys on one treg key.")
    desc = " ".join(parts)
    if hide_spend:
        title = _strip_dollars(title)
        desc = _strip_dollars(desc)
    return title, desc
