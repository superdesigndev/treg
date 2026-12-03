"""Caller-scoped connected-tool lookup for team MCP catalog_search BYOK marking."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

import httpx

from . import oauth_providers
from .domain.connections.authorization import method_spec, required_scopes, select_endpoint_methods

MAX_ENTRIES = 2048
INLINE_READ_TIMEOUT_S = 0.75
SUMMARY_TTL_S = 30.0
FAILURE_TTL_S = 10.0
_CACHE_KEY_SECRET = secrets.token_bytes(32)


@dataclass(frozen=True)
class ConnectedTool:
    name: str
    normalized_base_url: str
    host: str
    provider: str | None
    authorization_method: str | None
    secret_kind: str | None
    granted_scopes: frozenset[str] = frozenset()
    has_resource_ref: bool = False
    expired: bool = False
    secret_id: int = 0


@dataclass(frozen=True)
class TeamConnections:
    org_id: int | None
    team_slug: str | None
    tools: tuple[ConnectedTool, ...] = ()
    fail: str | None = None


def _normalize_url(raw: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname
    except ValueError:
        return "", ""
    if parsed.scheme not in ("http", "https") or not host:
        return "", ""
    netloc = parsed.netloc.rsplit("@", 1)[-1].lower()
    normalized = parsed._replace(scheme=parsed.scheme.lower(), netloc=netloc, query="", fragment="").geturl().rstrip("/")
    return normalized, host.lower()


def _tool_rows(body: object) -> list[dict] | None:
    if isinstance(body, dict):
        body = body.get("tools")
    return body if isinstance(body, list) and all(isinstance(row, dict) for row in body) else None


@lru_cache(maxsize=1)
def _providers_by_host() -> dict[str, set[str]]:
    by_host: dict[str, set[str]] = {}
    for service, provider in oauth_providers.REGISTRY.items():
        roots = (provider.base_url, *provider.legacy_base_urls, *(t.base_url for t in provider.catalog_targets))
        for url in roots:
            if host := _normalize_url(url)[1]:
                by_host.setdefault(host, set()).add(service)
    return by_host


def _summarize(rows: list[dict]) -> tuple[ConnectedTool, ...]:
    tools: list[ConnectedTool] = []
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        base_url = row.get("base_url")
        normalized, host = _normalize_url(base_url) if isinstance(base_url, str) else ("", "")
        provider = row.get("provider")
        provider = provider if isinstance(provider, str) and provider else None
        method = row.get("authorization_method")
        secret_kind = row.get("secret_kind")
        raw_scopes = row.get("granted_scopes")
        granted_scopes = (
            frozenset(s for s in raw_scopes if isinstance(s, str))
            if isinstance(raw_scopes, list) else frozenset()
        )
        bindings = row.get("bindings")
        secret_id = next(
            (b["secret_id"] for b in bindings
             if isinstance(b, dict) and isinstance(b.get("secret_id"), int)),
            0,
        ) if isinstance(bindings, list) else 0
        tools.append(ConnectedTool(
            name=name,
            normalized_base_url=normalized,
            host=host,
            provider=provider,
            authorization_method=method if isinstance(method, str) else None,
            secret_kind=secret_kind if isinstance(secret_kind, str) and secret_kind else None,
            granted_scopes=granted_scopes,
            has_resource_ref=row.get("has_resource_ref") is True,
            expired=row.get("expired") is True,
            secret_id=secret_id,
        ))
    return tuple(tools)


def cache_key(token: str, oauth_claims: dict | None) -> str:
    if oauth_claims is not None:
        c = oauth_claims
        material = f"oauth\x00{c['org']}\x00{c['sub']}\x00{c['tv']}\x00{c.get('sso_org_id')}"
    else:
        material = f"bearer\x00{token}"
    return hmac.new(_CACHE_KEY_SECRET, material.encode(), hashlib.sha256).hexdigest()


class ConnectionCache:
    """Bounded per-credential cache with singleflight coalescing and non-extending failure TTL."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, tuple[float, TeamConnections]] = {}
        self._inflight: dict[str, asyncio.Task[TeamConnections]] = {}

    def clear(self) -> None:
        self._entries.clear()
        for task in self._inflight.values():
            task.cancel()
        self._inflight.clear()

    async def get(self, key: str, load: Callable[[], Awaitable[TeamConnections]]) -> TeamConnections:
        hit = self._entries.get(key)
        if hit is not None and self._clock() < hit[0]:
            return hit[1]
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._load(key, load))
            self._inflight[key] = task
        return await asyncio.shield(task)

    async def _load(self, key: str, load: Callable[[], Awaitable[TeamConnections]]) -> TeamConnections:
        try:
            try:
                summary = await load()
            except Exception:  # noqa: BLE001 - catalog_search must fail open
                summary = TeamConnections(None, None, fail="tools_unavailable")
            now = self._clock()
            self._entries.pop(key, None)
            if len(self._entries) >= MAX_ENTRIES:
                expired = [k for k, (expiry, _) in self._entries.items() if expiry <= now]
                for k in expired or list(self._entries)[:MAX_ENTRIES // 4]:
                    self._entries.pop(k)
            ttl = FAILURE_TTL_S if summary.fail else SUMMARY_TTL_S
            self._entries[key] = (now + ttl, summary)
            return summary
        finally:
            if self._inflight.get(key) is asyncio.current_task():
                self._inflight.pop(key)


async def read_connections(
    api: AbstractAsyncContextManager[httpx.AsyncClient],
    resolve_org: Callable[[httpx.AsyncClient], Awaitable[tuple[int | None, str | None, dict | None]]],
) -> TeamConnections:
    org_id = slug = None
    try:
        async with asyncio.timeout(INLINE_READ_TIMEOUT_S):
            async with api as client:
                org_id, slug, problem = await resolve_org(client)
                if problem or org_id is None or not slug:
                    return TeamConnections(org_id, slug, fail="org_unavailable")
                response = await client.get("/tools", headers={"X-Treg-Org": slug})
            if response.status_code != 200:
                fail = "auth" if response.status_code in (401, 403) else "tools_unavailable"
                return TeamConnections(org_id, slug, fail=fail)
            if (rows := _tool_rows(response.json())) is None:
                return TeamConnections(org_id, slug, fail="invalid_tools")
            return TeamConnections(org_id, slug, _summarize(rows))
    except TimeoutError:
        return TeamConnections(org_id, slug, fail="timeout")
    except Exception:  # noqa: BLE001 - catalog_search must fail open
        return TeamConnections(org_id, slug, fail="tools_unavailable")


def endpoint_team_tool(ep: dict, connections: TeamConnections) -> ConnectedTool | None:
    service = ep.get("provider")
    provider = oauth_providers.get(service)
    if provider is None or not provider.base_url or provider.auth_kind == "public" or ep.get("status"):
        return None
    if methods := select_endpoint_methods(ep, ""):
        candidates: list[tuple[bool, int, bool, int, ConnectedTool]] = []
        for tool in connections.tools:
            if tool.provider != service:
                continue
            method = provider.authorization_method_name((tool.authorization_method or "").strip().lower())
            if method not in methods:
                continue
            spec = method_spec(provider, method)
            required = required_scopes(ep, spec)
            scope_gap = any(scope not in tool.granted_scopes for scope in required)
            priority = methods.index(method)
            exact = tool.name == (spec.connection_name if spec else service)
            candidates.append((scope_gap, priority, not exact, -tool.secret_id, tool))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[:4])
        scope_gap, _, _, _, chosen = candidates[0]
        if chosen.expired or scope_gap or (ep.get("required_resource") and not chosen.has_resource_ref):
            return None
        return chosen

    if host := ep.get("host"):
        raw_roots = tuple(target.base_url for target in provider.catalog_targets if target.host == host)
    else:
        raw_roots = (provider.base_url, *provider.legacy_base_urls)
    roots = tuple(norm for url in raw_roots if (norm := _normalize_url(url)[0]))
    ep_path = (ep.get("path") or "").split("?", 1)[0].strip().lstrip("/")
    by_host = _providers_by_host()
    for root in roots:
        target = f"{root}/{ep_path}".rstrip("/") if ep_path else root
        matches: list[ConnectedTool] = []
        for tool in connections.tools:
            base = tool.normalized_base_url
            if not base or not (target == base or target.startswith(base + "/")):
                continue
            if len(by_host.get(tool.host, ())) > 1:
                if tool.provider:
                    if tool.provider != service:
                        continue
                elif not (tool.name == service or tool.name.startswith(service + "-")):
                    continue
            matches.append(tool)
        if matches:
            longest = max(len(t.normalized_base_url) for t in matches)
            top = [t for t in matches if len(t.normalized_base_url) == longest]
            if len(top) == 1:
                chosen = top[0]
            else:
                # Mirror resolve_call: equal-length URL ties prefer the unique provider-backed tool.
                provider_owned = [t for t in top if t.provider]
                if len(provider_owned) != 1:
                    return None
                chosen = provider_owned[0]
            return None if chosen.expired else chosen

    for tool in connections.tools:
        if tool.provider == service:
            return None if tool.expired else tool
    return None


def is_oauth_billed(tool: ConnectedTool, billed_providers: frozenset[str]) -> bool:
    """Mirror resolve._oauth_billed_provider: only registry OAuth connects opted into billing are metered."""
    if tool.secret_kind != "oauth" or not tool.provider or tool.provider not in billed_providers:
        return False
    provider = oauth_providers.get(tool.provider)
    return provider is not None and provider.platform_billed
