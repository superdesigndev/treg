"""Caller-scoped connected-tool lookup for team MCP catalog_search BYOK marking."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from functools import lru_cache
from urllib.parse import urlsplit

import httpx

from . import crypto, oauth_providers
from .domain.connections.authorization import method_spec, required_scopes, select_endpoint_methods

MAX_ENTRIES = 2048
INLINE_READ_TIMEOUT_S = 0.75
SUMMARY_TTL_S = 30.0
FAILURE_TTL_S = 10.0
_CACHE_KEY_SALT = secrets.token_hex(16)


@dataclass(frozen=True)
class ProviderGrant:
    secret_id: int
    provider: str
    authorization_method: str
    secret_kind: str
    granted_scopes: frozenset[str] = frozenset()
    has_resource_ref: bool = False
    expired: bool = False


@dataclass(frozen=True)
class ConnectedTool:
    name: str
    base_url: str
    host: str
    grants: tuple[ProviderGrant, ...] = ()


@dataclass(frozen=True)
class TeamConnections:
    org_id: int | None
    team_slug: str | None
    tools: tuple[ConnectedTool, ...] = ()
    fail: str | None = None


def _normalize_url(raw: str) -> tuple[str, str]:
    if not raw.startswith(("http://", "https://")) or "?" in raw or "#" in raw:
        return "", ""
    if any(c.isspace() or ord(c) < 32 for c in raw):
        return "", ""
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname
    except ValueError:
        return "", ""
    if not host or parsed.username is not None or "\\" in parsed.netloc:
        return "", ""
    return raw.rstrip("/"), host


def _tool_rows(body: object) -> list[dict] | None:
    if isinstance(body, dict):
        body = body.get("tools")
    return body if isinstance(body, list) and all(isinstance(row, dict) for row in body) else None


def _provider_tool_roots(provider: oauth_providers.OAuthProvider) -> tuple[str, ...]:
    return (
        provider.base_url,
        *provider.legacy_base_urls,
        *(extra["base_url"] for extra in provider.extra_tools),
        *(dict(method.overrides).get("base_url") or "" for method in provider.authorization_methods),
    )


@lru_cache(maxsize=1)
def _providers_by_host() -> dict[str, set[str]]:
    by_host: dict[str, set[str]] = {}
    for service, provider in oauth_providers.REGISTRY.items():
        roots = (*_provider_tool_roots(provider), *(t.base_url for t in provider.catalog_targets))
        for url in roots:
            if host := _normalize_url(url)[1]:
                by_host.setdefault(host, set()).add(service)
    return by_host


def _provider_grants(rows: object) -> tuple[ProviderGrant, ...]:
    if not isinstance(rows, list):
        return ()
    grants: list[ProviderGrant] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = row.get("secret_id")
        provider = row.get("provider")
        if not isinstance(sid, int) or not isinstance(provider, str) or not provider:
            continue
        method = row.get("authorization_method")
        secret_kind = row.get("secret_kind")
        raw_scopes = row.get("granted_scopes")
        grants.append(ProviderGrant(
            secret_id=sid,
            provider=provider,
            authorization_method=method if isinstance(method, str) else "",
            secret_kind=secret_kind if isinstance(secret_kind, str) else "",
            granted_scopes=(frozenset(s for s in raw_scopes if isinstance(s, str))
                            if isinstance(raw_scopes, list) else frozenset()),
            has_resource_ref=row.get("has_resource_ref") is True,
            expired=row.get("expired") is True,
        ))
    return tuple(grants)


def _summarize(rows: list[dict]) -> tuple[ConnectedTool, ...]:
    tools: list[ConnectedTool] = []
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        base_url = row.get("base_url")
        base, host = _normalize_url(base_url) if isinstance(base_url, str) else ("", "")
        tools.append(ConnectedTool(name, base, host, _provider_grants(row.get("provider_grants"))))
    return tuple(tools)


def cache_key(token: str, oauth_claims: dict | None) -> str:
    if oauth_claims is not None:
        c = oauth_claims
        material = f"oauth\x00{c['org']}\x00{c['sub']}\x00{c['tv']}\x00{c.get('sso_org_id')}"
    else:
        material = f"bearer\x00{token}"
    return crypto.hash_token(f"{_CACHE_KEY_SALT}\x00{material}")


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


def _explicit_team_tool(
    ep: dict, provider: oauth_providers.OAuthProvider, methods: tuple[str, ...], tools: tuple[ConnectedTool, ...],
) -> ConnectedTool | None:
    candidates: list[tuple[bool, int, bool, int, ConnectedTool, ProviderGrant]] = []
    for tool in tools:
        for grant in tool.grants:
            if grant.provider != provider.service:
                continue
            method = provider.authorization_method_name(grant.authorization_method)
            if method not in methods:
                continue
            spec = method_spec(provider, method)
            required = required_scopes(ep, spec)
            scope_gap = any(scope not in grant.granted_scopes for scope in required)
            priority = methods.index(method)
            exact = tool.name == (spec.connection_name if spec else provider.service)
            candidates.append((scope_gap, priority, not exact, -grant.secret_id, tool, grant))
    if not candidates:
        return None
    scope_gap, _, _, _, tool, grant = min(candidates, key=lambda item: item[:4])
    if grant.expired or scope_gap or (ep.get("required_resource") and not grant.has_resource_ref):
        return None
    return tool


def endpoint_team_tool(ep: dict, connections: TeamConnections) -> ConnectedTool | None:
    service = ep.get("provider")
    if oauth_providers.is_paused(service):
        return None
    provider = oauth_providers.get(service)
    if provider is None or not provider.base_url or ep.get("status"):
        return None
    profile = provider
    catalog_host = str(ep.get("host") or "").strip().lower() if provider.catalog_targets else ""
    if catalog_host:
        try:
            profile = provider.profile_for_catalog_host(catalog_host)
        except ValueError:
            return None
    if methods := select_endpoint_methods(ep, ""):
        return _explicit_team_tool(ep, provider, methods, connections.tools)

    path = (ep.get("path") or "/").lstrip("/")
    upstream = f"{profile.base_url.rstrip('/')}/{path}"
    by_host = _providers_by_host()
    for target in profile.tool_lookup_urls(upstream):
        matches = [
            t for t in connections.tools
            if t.base_url and (target == t.base_url or target.startswith(t.base_url + "/"))
        ]
        if not matches:
            continue
        longest = max(len(t.base_url) for t in matches)
        top = [t for t in matches if len(t.base_url) == longest]
        if len(top) > 1:
            provider_owned = [t for t in top if t.grants]
            if len(provider_owned) != 1:
                return None
            top = provider_owned
        chosen = top[0]
        siblings = by_host.get(chosen.host, ())
        if len(siblings) > 1:
            if chosen.grants:
                if not any(g.provider == service for g in chosen.grants):
                    return None
            else:
                named_service = max(
                    (s for s in siblings if chosen.name == s or chosen.name.startswith(s + "-")),
                    key=len, default=service,
                )
                if named_service != service:
                    return None
        return None if any(g.expired for g in chosen.grants) else chosen

    if provider.auth_kind == "public" or not catalog_host:
        return None
    if any(_normalize_url(url)[1] == catalog_host for url in _provider_tool_roots(provider)):
        return None
    latest = max(
        ((g, t) for t in connections.tools for g in t.grants if g.provider == service),
        key=lambda pair: pair[0].secret_id, default=None,
    )
    if latest is None:
        return None
    grant, tool = latest
    if grant.expired:
        return None
    return replace(tool, grants=(grant,))


def is_oauth_billed(tool: ConnectedTool, billed_providers: frozenset[str]) -> bool:
    for grant in tool.grants:
        if grant.secret_kind != "oauth" or grant.provider not in billed_providers:
            continue
        provider = oauth_providers.get(grant.provider)
        if provider is not None and provider.platform_billed:
            return True
    return False
