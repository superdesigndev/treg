"""Application-wide HTTP middleware owned by the composition boundary."""

from __future__ import annotations

import base64
import gzip
import io
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.datastructures import MutableHeaders

from . import client_notice
from .application import cli_releases
from .config import LEGACY_PUBLIC_HOSTS, get_settings
from .domain.identity import session as sess


# The pre-treg.to hostnames must keep answering the API forever: every installed CLI, skill.md
# and .mcp.json in the wild points here with a Bearer token, and most HTTP clients STRIP the
# Authorization header when a redirect crosses hosts (and some MCP clients follow no redirects at
# all). So only browser-facing public web pages redirect to the canonical host; everything else
# (/call/, /mcp*, auth callbacks, webhooks, agent-fetched pages like /vendor-listing and *.md,
# catalog JSON routes, install scripts fetched by `curl | sh` without -L) stays served in place.
_LEGACY_HOSTS = set(LEGACY_PUBLIC_HOSTS)
# Public web pages for ANONYMOUS visitors only. A session cookie is host-scoped, so bouncing a
# signed-in browser to the canonical host silently logs it out mid-flow (the invite confirmation,
# for one, sets a legacy-host session and then lands on `/?invite_org=...`).
# robots.txt and sitemap.xml join them for a search-engine reason rather than a marketing one: the
# sitemap names canonical `public_url` URLs, and a sitemap whose own address is on a different host
# than the URLs inside it is cross-submission, which a crawler may ignore. Redirecting both means
# the legacy name resolves to one crawlable site, not a duplicate of it.
_REDIRECT_EXACT_PATHS: frozenset[str] = frozenset({
    "/", "/login", "/terms", "/privacy", "/support", "/contact", "/help", "/tutorial",
    "/robots.txt", "/sitemap.xml", "/catalog", "/docs", "/pricing", "/rankings", "/compare",
    "/use-cases", "/workflows", "/agents", "/blog", "/resources", "/showcase", "/search",
    "/start", "/sheets", "/people-search", "/leads-signals", "/jobs-api", "/local-business",
    "/reviews", "/recruit", "/web-access", "/doomscroll", "/grokbot", "/fable", "/gpt6",
    "/ugc", "/aigc", "/aeo", "/rea-growth", "/rea-marketing", "/rea-seo", "/social", "/jev",
    "/follower-analysis", "/gtm-engineering", "/ai-ads", "/ai-seo", "/enrich-arena",
    "/enrich-arena/leaderboard", "/enrich-arena/people-search-bench", "/web-arena",
})
_REDIRECT_PREFIXES: tuple[str, ...] = (
    "/catalog/",
    "/tools/",
    "/compare/",
    "/use-cases/",
    "/workflows/",
    "/agents/",
    "/blog/",
    "/docs/",
    "/connectors/",
    "/plugins/",
)
# API/JSON subpaths under the public prefixes above that must stay served in place on legacy hosts.
# Mirrors `_CATALOG_RESERVED` in `routers/web.py` without importing the router layer here.
_REDIRECT_PREFIX_EXCLUSIONS: tuple[str, ...] = (
    "/catalog/search",
    "/catalog/find",
    "/catalog/platforms",
    "/catalog/providers",
    "/catalog/endpoints",
    "/catalog/examples",
    "/catalog/call",
    "/tools/by-name",
    "/docs/api",
    "/docs/oauth2-redirect",
    "/rankings/data/",
    "/rankings/badge/",
)
# The auth ENTRY points redirect unconditionally, and that is a correctness fix, not a marketing
# one: each parks a host-scoped cookie and then continues on `public_url`; started on the legacy
# host, the continuation never sees the cookie. /auth/github + /auth/google set the CSRF state
# cookie the provider callback must find (`bad_state` otherwise); GET /oauth/authorize, signed out,
# parks the whole authorization request in `treg_oauth_return` and sends the browser through `/` to
# sign in. Exact paths only; the /callback routes (and POST /oauth/authorize, the consent approval)
# must keep serving in place; the middleware only touches GET/HEAD.
_REDIRECT_ALWAYS = {"/auth/github", "/auth/google", "/oauth/authorize"}


def _is_public_web_redirect_path(path: str) -> bool:
    if path.endswith(".md"):
        return False
    if path in _REDIRECT_EXACT_PATHS:
        return True
    if not path.startswith(_REDIRECT_PREFIXES):
        return False
    return not any(
        path == excluded or path.startswith(excluded if excluded.endswith("/") else f"{excluded}/")
        for excluded in _REDIRECT_PREFIX_EXCLUSIONS
    )


class _AdminPortMiddleware:
    """Answer 404 for `/admin` and everything under it unless the connection arrived on
    `admin_port`. The accepting socket decides, not anything the request says about itself."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and (path == "/admin" or path.startswith("/admin/")):
            admin_port = get_settings().admin_port
            server = scope.get("server") or (None, None)
            if admin_port is not None and server[1] != admin_port:
                return await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
        return await self.app(scope, receive, send)


class _LegacyHostRedirectMiddleware:
    """Redirect marketing pages (301) and auth entries (302) from a legacy host to the canonical
    host. Auth entries get a temporary redirect: their URLs carry one-shot OAuth parameters, and a
    cached permanent answer is exactly the wrong thing to keep."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        host = request.headers.get("host", "").split(":")[0].rstrip(".").lower()
        if request.method in ("GET", "HEAD") and host in _LEGACY_HOSTS:
            path = request.url.path
            always = path in _REDIRECT_ALWAYS
            if always or (_is_public_web_redirect_path(path) and sess.COOKIE not in request.cookies):
                canonical = get_settings().public_url.rstrip("/")
                # hostname equality, not substring: a self-hoster whose public_url IS a legacy host
                # must keep serving in place, but "not-treg.superdesign.dev" must not.
                if host != ((urlsplit(canonical).hostname or "").rstrip(".").lower()):
                    target = canonical + path
                    if request.url.query:
                        target += "?" + request.url.query
                    response = RedirectResponse(target, status_code=302 if always else 301)
                    return await response(scope, receive, send)
        return await self.app(scope, receive, send)


_CSP_SOURCES = {
    "default-src": "'self'",
    "script-src": "'self' {analytics} https://*.posthog.com https://widget.intercom.io "
                  "https://js.intercomcdn.com https://challenges.cloudflare.com https://cdn.jsdelivr.net "
                  "https://www.googletagmanager.com https://accounts.google.com/gsi/client",
    "style-src": "'self' 'unsafe-inline' https://accounts.google.com/gsi/style https://fonts.googleapis.com https://cdn.jsdelivr.net",
    "font-src": "'self' data: https://fonts.gstatic.com https://js.intercomcdn.com https://fonts.intercomcdn.com",
    "img-src": "'self' data: blob: https:",
    "media-src": "'self' blob: https:",
    "connect-src": "'self' {analytics} https://*.posthog.com https://*.intercom.io wss://*.intercom.io "
                   "https://*.intercomcdn.com https://*.google-analytics.com https://*.googletagmanager.com "
                   "https://challenges.cloudflare.com https://cdn.jsdelivr.net https://accounts.google.com/gsi/",
    "frame-src": "'self' https://accounts.google.com/gsi/ https://challenges.cloudflare.com https://www.youtube.com https://www.youtube-nocookie.com "
                 "https://*.intercom.io https://intercom-sheets.com",
    "worker-src": "'self' blob:",
    "object-src": "'none'",
    "base-uri": "'self'",
    "frame-ancestors": "'none'",
}


def _csp_report_only() -> tuple[str, str | None]:
    """The report-only Content-Security-Policy for HTML pages, and its Reporting-Endpoints value.
    Violations go to PostHog's CSP endpoint through the browser analytics host, sampled."""
    s = get_settings()
    analytics = s.posthog_page_host
    directives = [f"{name} {sources.format(analytics=analytics)}" for name, sources in _CSP_SOURCES.items()]
    if not s.posthog_key:
        return "; ".join(directives), None
    report = (f"{analytics}/report/?token={s.posthog_key}"
              f"&sample_rate={s.csp_report_sample_rate:g}&v=1")
    directives += [f"report-uri {report}", "report-to csp"]
    return "; ".join(directives), f'csp="{report}"'


class _SecurityHeadersMiddleware:
    """The dashboard is an authenticated app; ship the baseline hardening headers it was missing —
    nosniff, clickjacking protection (X-Frame-Options), and a tight Referrer-Policy. `setdefault`
    so the /call proxy's own stricter CSP/nosniff isn't clobbered."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_security_headers(message):
            if message["type"] == "http.response.start":
                message = dict(message, headers=list(message.get("headers", [])))
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                # Credential refusals can precede the token handler.
                if scope["path"] == "/auth/cli-token":
                    headers["Cache-Control"] = "no-store"
                    headers.add_vary_header("X-Treg-Key-Protocol")
                elif scope["path"].startswith("/auth/setup-code"):
                    headers["Cache-Control"] = "no-store"
                # HSTS pins the browser to https so a spoofed X-Forwarded-Proto can't downgrade the
                # session cookie onto cleartext (browsers ignore it over http, so dev is unaffected).
                headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
                if (headers.get("content-type", "").startswith("text/html")
                        and "content-security-policy" not in headers):
                    policy, endpoints = _csp_report_only()
                    headers.setdefault("Content-Security-Policy-Report-Only", policy)
                    if endpoints:
                        headers.setdefault("Reporting-Endpoints", endpoints)
            await send(message)

        return await self.app(scope, receive, send_with_security_headers)


class _ClientNoticeMiddleware:
    """Answers a CLI that sends `X-Treg-Client-Version` with `X-Treg-Client-Notice` when the stable
    channel's named release or the operator's `cli_min_version` says it is behind (client_notice.py)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        settings = get_settings()
        latest = settings.cli_stable_version if cli_releases.is_binary_release(settings.cli_stable_version) else ""
        if not (latest or settings.cli_min_version):
            return await self.app(scope, receive, send)
        version = next((v.decode("latin-1") for k, v in scope.get("headers", [])
                        if k == b"x-treg-client-version"), "")
        text = client_notice.notice(version, latest=latest, minimum=settings.cli_min_version)
        if not text:
            return await self.app(scope, receive, send)

        async def send_with_notice(message):
            if message["type"] == "http.response.start":
                message = dict(message, headers=list(message.get("headers", [])))
                MutableHeaders(scope=message)[client_notice.NOTICE_HEADER] = text
            await send(message)

        return await self.app(scope, receive, send_with_notice)


class _DevTitleMiddleware:
    """On a local dev server, every page's `<title>` starts with "[dev] ", so its browser tab is told
    apart from treg.to's at a glance. Registered only when `Settings.local_dev` holds; it buffers an
    HTML response to rewrite it, and leaves every other response alone."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start: dict | None = None
        body: list[bytes] = []

        async def send_marked(message):
            nonlocal start
            if message["type"] == "http.response.start":
                ctype = MutableHeaders(scope=message).get("content-type", "")
                if not ctype.startswith("text/html"):
                    return await send(message)
                start = message
                return None
            if start is None:
                return await send(message)
            body.append(message.get("body", b""))
            if message.get("more_body"):
                return None
            html = b"".join(body).replace(b"<title>", b"<title>[dev] ", 1)
            headers = MutableHeaders(scope=dict(start, headers=list(start.get("headers", []))))
            if "content-length" in headers:
                headers["content-length"] = str(len(html))
            await send(dict(start, headers=headers.raw))
            await send({"type": "http.response.body", "body": html})

        return await self.app(scope, receive, send_marked)


_BODY_ENC_HEADER = b"x-treg-body-encoding"
_GUNZIPPED_BODY_MAX = 32 * 1024 * 1024


class _BodyTooLarge(Exception):
    pass


def _gunzip(raw: bytes) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
        out = f.read(_GUNZIPPED_BODY_MAX + 1)
    if len(out) > _GUNZIPPED_BODY_MAX:
        raise _BodyTooLarge
    return out


def _decode_request_body(raw: bytes, enc: str) -> bytes:
    """Undo the transforms named in `enc` (left to right; `+`/`,`-separated). Supports `base64` and
    `gzip`, combinable (e.g. `base64+gzip` = base64-decode then gunzip). This lets a client smuggle a
    body whose plaintext (SQL, HTML) would otherwise trip an upstream WAF that inspects request bodies
    -- the edge sees only opaque base64, the server restores the real bytes before any route reads them.
    `gzip` may appear once, and its output is limited to `_GUNZIPPED_BODY_MAX`."""
    out = raw
    steps = [s.strip().lower() for s in enc.replace(",", "+").split("+") if s.strip()]
    if steps.count("gzip") > 1:
        raise ValueError("gzip may be applied only once")
    for step in steps:
        if step == "base64":
            out = base64.b64decode(out)
        elif step == "gzip":
            out = _gunzip(out)
        else:
            raise ValueError(f"unsupported body encoding: {step}")
    return out


class _BodyDecodeMiddleware:
    """Pure-ASGI: when a request carries `X-Treg-Body-Encoding`, decode the body before routing. The
    JSON endpoints (Pydantic re-reads the decoded body) and the /call proxy (which relays
    request.body() upstream) then both see the real bytes. No-op for requests without the header."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        enc = next((v.decode("latin-1") for k, v in scope["headers"] if k == _BODY_ENC_HEADER), None)
        if enc is None:
            return await self.app(scope, receive, send)
        chunks: list[bytes] = []
        consumed_messages = []
        body_complete = False
        while True:
            msg = await receive()
            consumed_messages.append(msg)
            if msg["type"] == "http.request":
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    body_complete = True
                    break
            else:
                break

        # A decoder needs the complete encoded payload. If the client disconnected mid-body, pass
        # the messages already observed through unchanged so downstream sees the real disconnect.
        if not body_complete:
            async def replay_incomplete():
                if consumed_messages:
                    return consumed_messages.pop(0)
                return await receive()

            return await self.app(scope, replay_incomplete, send)
        raw = b"".join(chunks)
        try:
            decoded = _decode_request_body(raw, enc)
        except _BodyTooLarge:
            return await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
        except Exception:  # noqa: BLE001 -- a malformed encoded body is a client error, not a 500
            return await JSONResponse({"detail": "invalid X-Treg-Body-Encoding body"}, status_code=400)(scope, receive, send)
        # Strip the marker, drop content-encoding, and fix content-length to the decoded size.
        headers = [(k, v) for k, v in scope["headers"]
                   if k not in (_BODY_ENC_HEADER, b"content-length", b"content-encoding")]
        headers.append((b"content-length", str(len(decoded)).encode("latin-1")))
        new_scope = dict(scope, headers=headers)
        delivered = False

        async def receive_decoded():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": decoded, "more_body": False}
            return await receive()

        return await self.app(new_scope, receive_decoded, send)


for _middleware in (
    _AdminPortMiddleware,
    _LegacyHostRedirectMiddleware,
    _SecurityHeadersMiddleware,
    _BodyDecodeMiddleware,
):
    _middleware.__module__ = "treg.api"
