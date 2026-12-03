"""Caller-scoped connected-tool lookup for team MCP catalog_search BYOK marking."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

import httpx

from . import oauth_providers
from .domain.connections.authorization import select_endpoint_methods

MAX_ENTRIES = 2048
INLINE_READ_TIMEOUT_S = 0.75
SUMMARY_TTL_S = 30.0
FAILURE_TTL_S = 10.0


@dataclass(frozen=True)
class ConnectedTool:
    name: str
    normalized_base_url: str
    host: str
    provider: str | None
    authorization_method: str | None
    secret_kind: str | None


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
        tools.append(ConnectedTool(
            name=name,
            normalized_base_url=normalized,
            host=host,
            provider=provider,
            authorization_method=method if isinstance(method, str) else None,
            secret_kind=secret_kind if isinstance(secret_kind, str) and secret_kind else None,
        ))
    return tuple(tools)


def cache_key(token: str, oauth_claims: dict | None) -> str:
    if oauth_claims is not None:
        c = oauth_claims
        material = f"oauth\x00{c['org']}\x00{c['sub']}\x00{c['tv']}\x00{c.get('sso_org_id')}"
    else:
        material = f"bearer\x00{token}"
    return hashlib.sha256(material.encode()).hexdigest()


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
        for method in methods:
            for tool in connections.tools:
                if (tool.provider == service
                        and provider.authorization_method_name((tool.authorization_method or "").strip().lower()) == method):
                    return tool
        return None

    if host := ep.get("host"):
        raw_roots = tuple(target.base_url for target in provider.catalog_targets if target.host == host)
    else:
        raw_roots = (provider.base_url, *provider.legacy_base_urls)
    roots = tuple(norm for url in raw_roots if (norm := _normalize_url(url)[0]))
    by_host = _providers_by_host()
    for tool in connections.tools:
        if tool.provider == service:
            return tool
        base = tool.normalized_base_url
        if not base or not any(root == base or root.startswith(base + "/") for root in roots):
            continue
        if len(by_host.get(tool.host, ())) > 1 and (
            tool.provider or not (tool.name == service or tool.name.startswith(service + "-"))
        ):
            continue
        return tool
    return None


def is_oauth_billed(tool: ConnectedTool, billed_providers: frozenset[str]) -> bool:
    """Mirror resolve._oauth_billed_provider: only registry OAuth connects opted into billing are metered."""
    if tool.secret_kind != "oauth" or not tool.provider or tool.provider not in billed_providers:
        return False
    provider = oauth_providers.get(tool.provider)
    return provider is not None and provider.platform_billed
