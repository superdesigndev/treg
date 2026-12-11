"""The legacy-host redirect (treg.superdesign.dev → treg.to).

Only browser-facing marketing pages — and only for ANONYMOUS visitors — 301 to the canonical host.
Everything else is served in place on the legacy host forever: installed CLIs/skills point there
with Bearer tokens, HTTP clients strip Authorization on a cross-host redirect (some MCP clients
follow no redirects at all), session cookies are host-scoped, and `curl {BASE}/install.sh | sh`
runs without -L. The OAuth login ENTRY points are the one unconditional redirect: their state
cookie must be set on the host the callback lands on.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from treg.bootstrap_http import _is_public_web_redirect_path
from treg.domain.identity import session as sess
from treg.api import app
from treg.config import LEGACY_PUBLIC_HOSTS, PUBLIC_HOST_ALIASES, get_settings

LEGACY = {"host": "treg.superdesign.dev"}
TREG_IO = {"host": "treg.io"}
OFF_HOST_CODES = (301, 302, 303, 307, 308)   # any of these off-host would strand a client

_DEEP_PUBLIC_PATHS = (
    "/",
    "/people-search?utm_source=x&utm_medium=social&ref=abc",
    "/docs",
    "/rankings",
    "/catalog/people",
    "/catalog/people/search",
    "/tools/crawl4ai",
    "/compare/treg-vs-clay",
    "/robots.txt",
    "/sitemap.xml",
)

_EXCLUDED_IN_PLACE_PATHS = (
    "/catalog/search?q=email",
    "/catalog/find?q=email",
    "/catalog/platforms",
    "/catalog/platforms/google",
    "/catalog/providers/apollo",
    "/catalog/endpoints/foo",
    "/catalog/examples/foo",
    "/catalog/call/x",
    "/tools/by-name/example",
    "/docs/api",
    "/docs/oauth2-redirect",
    "/rankings/data/tools",
    "/rankings/badge/apollo.svg",
    "/enrich-arena/arena.js",
    "/compare/treg-vs-clay.md",
    "/use-cases/x.md",
    "/workflows/x.md",
    "/agents/claude.md",
    "/docs/mcp.md",
    "/tutorial.md",
    "/rea-growth.md",
    "/llms.txt",
    "/install.sh",
    "/call/x/y",
    "/mcp",
    "/.well-known/oauth-protected-resource",
)


@pytest.fixture
async def raw_client(monkeypatch):
    """No auth, no upstream — routing behavior only. Host is set per-request. The test env's
    public_url is not production's; pin it so the Location assertions mean something."""
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://treg.to")
    monkeypatch.setenv("TREG_PUBLIC_HOST_ALIASES", '["treg.superdesign.dev","treg.to"]')
    get_settings.cache_clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
        yield c
    get_settings.cache_clear()


async def test_marketing_pages_redirect_when_anonymous(raw_client):
    for path in ("/", "/login", "/terms", "/privacy", "/support", "/contact", "/help", "/tutorial"):
        r = await raw_client.get(path, headers=LEGACY)
        assert r.status_code == 301, path
        assert r.headers["location"] == f"https://treg.to{path}", path


async def test_query_string_survives_the_redirect(raw_client):
    r = await raw_client.get("/?utm_source=x", headers=LEGACY)
    assert r.status_code == 301
    assert r.headers["location"] == "https://treg.to/?utm_source=x"


async def test_head_uses_the_same_redirect_contract(raw_client):
    r = await raw_client.head("/support?from=head", headers=LEGACY)
    assert r.status_code == 301
    assert r.headers["location"] == "https://treg.to/support?from=head"


async def test_a_session_holder_is_never_bounced_off_their_cookies(raw_client):
    # The invite flow sets a legacy-host session then lands on `/?invite_org=…` — a redirect here
    # would strand the browser on the canonical host without the session it just minted.
    for path in ("/", "/login", "/tutorial"):
        r = await raw_client.get(f"{path}?invite_org=1", headers=LEGACY,
                                 cookies={sess.COOKIE: "any-value"})
        assert r.status_code not in OFF_HOST_CODES or \
            "treg.to" not in r.headers.get("location", ""), path


async def test_auth_entries_redirect_even_with_a_session(raw_client):
    # The login entries' CSRF state cookie — and anonymous /oauth/authorize's continuation cookie —
    # must be minted on the host the flow continues on (public_url), so these redirect
    # unconditionally, and TEMPORARILY (302): their URLs carry one-shot OAuth parameters.
    for path in ("/auth/github", "/auth/google", "/oauth/authorize"):
        for cookies in ({}, {sess.COOKIE: "any-value"}):
            r = await raw_client.get(f"{path}?client_id=c&state=s", headers=LEGACY, cookies=cookies)
            assert r.status_code == 302, path
            assert r.headers["location"] == f"https://treg.to{path}?client_id=c&state=s", path


async def test_api_and_agent_surfaces_are_served_in_place_on_the_legacy_host(raw_client):
    # Never redirected, in ANY flavor — whatever these routes answer (200/401/404/405…), the
    # Location of a same-host redirect is fine, but nothing may point off-host.
    for path in ("/meta", "/llms.txt", "/install.sh", "/selfhost.sh", "/skill.md",
                 "/quickstart.md", "/tutorial.md", "/vendor-listing", "/vendor-listing.md",
                 "/catalog/search", "/call/x/some-tool", "/auth/me", "/auth/github/callback",
                 "/auth/google/callback", "/auth/cli/poll", "/billing/stripe/webhook",
                 "/.well-known/oauth-protected-resource"):
        r = await raw_client.get(path, headers=LEGACY)
        assert not (r.status_code in OFF_HOST_CODES
                    and "treg.to" in r.headers.get("location", "")), path


async def test_post_is_never_redirected(raw_client):
    r = await raw_client.post("/", headers=LEGACY)
    assert r.status_code not in OFF_HOST_CODES


async def test_lookalike_host_is_not_treated_as_canonical(raw_client):
    # The self-hoster guard is hostname EQUALITY with public_url, not substring: a lookalike like
    # not-treg.superdesign.dev is simply an unknown Host — served, never redirected.
    r = await raw_client.get("/", headers={"host": "not-treg.superdesign.dev"})
    assert r.status_code == 200


async def test_canonical_host_is_untouched(raw_client):
    r = await raw_client.get("/", headers={"host": "treg.to"})
    assert r.status_code == 200


async def test_legacy_mcp_host_and_oauth_audience_stay_valid(raw_client):
    # The transport allow-list and the token-audience set must both keep honouring the legacy name —
    # every pre-move .mcp.json and OAuth grant depends on it.
    from treg import mcp
    from treg.domain.identity import mcp_oauth

    # List MEMBERSHIP (exact strings), not substring checks — .count() keeps CodeQL from reading
    # these as URL-substring sanitization.
    hosts, origins = mcp._allowed_hosts(), mcp._allowed_origins()
    assert hosts.count("treg.superdesign.dev") == 1
    assert origins.count("https://treg.superdesign.dev") == 1
    # The SDK compares exactly, and `host:443` is a valid spelling of the https default —
    # both names must allow it, for Host and for Origin.
    assert hosts.count("treg.superdesign.dev:443") == 1
    assert origins.count("https://treg.superdesign.dev:443") == 1
    assert "https://treg.superdesign.dev/mcp/" in mcp_oauth.mcp_resource_audiences()
    # A pre-move access token — audience = the legacy resource URL — must still validate, and so
    # must the canonical one; a token minted for someone else's server must not.
    old = mcp_oauth.make_access_token(user_id=1, org_id=1, scope="treg:read", token_version=0,
                                      audience="https://treg.superdesign.dev/mcp/")
    assert mcp_oauth.read_access_token_any(old) is not None
    foreign = mcp_oauth.make_access_token(user_id=1, org_id=1, scope="treg:read", token_version=0,
                                          audience="https://evil.example/mcp/")
    assert mcp_oauth.read_access_token_any(foreign) is None
    # Slash-variant spellings of OUR resource normalize onto the canonical member — a grant row
    # stored as `…/mcp` (accepted by the forgiving authorize compare) must mint a live token.
    for ours in ("https://treg.superdesign.dev/mcp", "https://treg.superdesign.dev/mcp/"):
        assert mcp_oauth.normalize_resource(ours) == "https://treg.superdesign.dev/mcp/"
    assert mcp_oauth.normalize_resource("https://evil.example/mcp") == "https://evil.example/mcp"


async def test_canonical_and_legacy_resources_are_the_same_server(raw_client):
    # A grant consented on one name must stay exchangeable/refreshable by a client re-based onto
    # the other — in BOTH directions, and regardless of slash spelling. (Round-2's refactor of
    # this helper silently dropped the cross-name rule; round-3 review caught it.)
    from treg.routers.auth import _same_mcp_resource
    canon, legacy = "https://treg.to/mcp/", "https://treg.superdesign.dev/mcp/"
    assert _same_mcp_resource(canon, legacy)
    assert _same_mcp_resource(legacy, canon)
    assert _same_mcp_resource(legacy.rstrip("/"), canon)
    assert not _same_mcp_resource(canon, "https://evil.example/mcp/")
    assert _same_mcp_resource("https://evil.example/mcp/", "https://evil.example/mcp/")


async def test_configured_alias_is_a_valid_mcp_origin_and_resource(monkeypatch):
    from treg import mcp
    from treg.config import get_settings
    from treg.domain.identity import mcp_oauth

    monkeypatch.setattr(get_settings(), "public_host_aliases",
                        (*get_settings().public_host_aliases, "alias.example"))
    assert mcp._allowed_hosts().count("alias.example:443") == 1
    assert mcp._allowed_origins().count("https://alias.example") == 1
    for version, path in (("v1", "mcp/"), ("v2", "mcp/v2/")):
        resource = f"https://alias.example/{path}"
        assert resource in mcp_oauth.mcp_resource_audiences(version)
        assert mcp_oauth.mcp_resource_version(resource) == version
    foreign = mcp_oauth.make_access_token(user_id=1, org_id=1, scope="treg:read", token_version=0,
                                         audience="https://untrusted.example/mcp/")
    assert mcp_oauth.read_access_token_any(foreign) is None


async def test_login_round_trip_is_anchored_to_the_host_it_started_on(raw_client):
    # The provider compares the exchange's redirect_uri byte-for-byte with the authorization
    # request's. A login in flight across the cutover deploy lives entirely on the legacy host —
    # its callback exchange must keep naming that host, not public_url.
    from starlette.requests import Request as StarletteRequest

    from treg.routers.auth import _login_callback_base

    def req(host: str) -> StarletteRequest:
        return StarletteRequest({"type": "http", "method": "GET", "path": "/",
                                 "headers": [(b"host", host.encode())], "query_string": b""})

    assert _login_callback_base(req("treg.superdesign.dev")) == "https://treg.superdesign.dev"
    assert _login_callback_base(req("treg.superdesign.dev:443")) == "https://treg.superdesign.dev"
    assert _login_callback_base(req("treg.to")) == "https://treg.to"
    assert _login_callback_base(req("anything.else")) == "https://treg.to"


async def test_links_never_take_a_host_outside_this_deployment(raw_client):
    from starlette.requests import Request as StarletteRequest

    from treg.routers.auth_helpers import trusted_public_base
    from treg.routers.billing import _return_base

    def req(host: str) -> StarletteRequest:
        return StarletteRequest({"type": "http", "method": "POST", "path": "/", "scheme": "http",
                                 "headers": [(b"host", host.encode()), (b"x-forwarded-proto", b"https")],
                                 "query_string": b""})

    for build in (trusted_public_base, _return_base):
        assert build(req("attacker.example")) == "https://treg.to"
        assert build(req("treg.to.attacker.example")) == "https://treg.to"
        assert build(req("")) == "https://treg.to"
        assert build(req("treg.superdesign.dev")) == "https://treg.superdesign.dev"


async def test_env_revert_is_a_complete_rollback(monkeypatch):
    """The staged-rollout contract: with TREG_PUBLIC_URL back on the OLD name, everything minted
    while treg.to was canonical keeps working (symmetric aliases), and no redirect can loop —
    treg.to is never a redirect SOURCE, so a browser-cached old→new 301 meets no new→old answer."""
    from httpx import ASGITransport, AsyncClient

    from treg import mcp
    from treg.domain.identity import mcp_oauth
    from treg.api import app

    monkeypatch.setenv("TREG_PUBLIC_URL", "https://treg.superdesign.dev")
    monkeypatch.setenv("TREG_PUBLIC_HOST_ALIASES", '["treg.superdesign.dev","treg.to"]')
    get_settings.cache_clear()
    try:
        # Recognition stays symmetric: treg.to tokens/hosts/origins remain valid.
        tok = mcp_oauth.make_access_token(user_id=1, org_id=1, scope="treg:read", token_version=0,
                                          audience="https://treg.to/mcp/")
        assert mcp_oauth.read_access_token_any(tok) is not None
        assert mcp._allowed_hosts().count("treg.to") == 1
        assert mcp._allowed_origins().count("https://treg.to") == 1
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            # Neither host redirects: canonical == old suppresses the marketing 301s, and treg.to
            # is not a redirect source by design.
            for host in ("treg.superdesign.dev", "treg.to"):
                r = await c.get("/", headers={"host": host})
                assert r.status_code == 200, host
    finally:
        get_settings.cache_clear()


async def test_self_hosted_defaults_accept_only_the_configured_public_host(monkeypatch):
    from treg import mcp
    from treg.application.hub import treg_hosts
    from treg.domain.identity import mcp_oauth
    from treg.infra import turnstile

    monkeypatch.delenv("TREG_PUBLIC_HOST_ALIASES", raising=False)
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://registry.example")
    get_settings.cache_clear()
    try:
        assert get_settings().public_host_aliases == ()
        assert mcp._allowed_hosts().count("registry.example") == 1
        assert mcp._allowed_origins().count("https://registry.example") == 1
        assert mcp_oauth.mcp_resource_audiences() == {"https://registry.example/mcp/"}
        assert treg_hosts() == {"registry.example"}
        assert turnstile.hostnames() == {"registry.example"}
        for host in ("treg.to", "treg.superdesign.dev"):
            assert mcp._allowed_hosts().count(host) == 0
            assert mcp._allowed_origins().count(f"https://{host}") == 0
    finally:
        get_settings.cache_clear()


async def test_treg_io_redirects_public_pages_with_query_string(raw_client):
    for host in ("treg.io", "www.treg.io", "www.treg.to"):
        for path in _DEEP_PUBLIC_PATHS:
            for method in ("GET", "HEAD"):
                r = await raw_client.request(method, path, headers={"host": host})
                assert r.status_code == 301, (host, method, path)
                assert r.headers["location"] == f"https://treg.to{path}", (host, method, path)


async def test_legacy_superdesign_redirects_deep_public_seo_routes(raw_client):
    for path in _DEEP_PUBLIC_PATHS:
        for method in ("GET", "HEAD"):
            r = await raw_client.request(method, path, headers=LEGACY)
            assert r.status_code == 301, (method, path)
            assert r.headers["location"] == f"https://treg.to{path}", (method, path)


async def test_legacy_exclusions_stay_in_place(raw_client):
    from treg.routers.web import _CATALOG_RESERVED

    for host in ("treg.superdesign.dev", "treg.io"):
        for path in _EXCLUDED_IN_PLACE_PATHS:
            r = await raw_client.get(path, headers={"host": host})
            assert not (r.status_code in OFF_HOST_CODES
                        and "treg.to" in r.headers.get("location", "")), (host, path, r.status_code)

    for seg in _CATALOG_RESERVED:
        assert not _is_public_web_redirect_path(f"/catalog/{seg}"), seg
        assert not _is_public_web_redirect_path(f"/catalog/{seg}/item"), seg


async def test_treg_io_auth_entries_redirect_302(raw_client):
    for path in ("/auth/github?state=s", "/auth/google?state=s", "/oauth/authorize?client_id=c"):
        for cookies in ({}, {sess.COOKIE: "any-value"}):
            r = await raw_client.get(path, headers=TREG_IO, cookies=cookies)
            assert r.status_code == 302, path
            assert r.headers["location"] == f"https://treg.to{path}", path


async def test_treg_io_not_in_mcp_or_oauth_audiences(raw_client):
    from treg import mcp
    from treg.domain.identity import mcp_oauth

    assert "treg.to" not in LEGACY_PUBLIC_HOSTS
    assert "treg.io" not in PUBLIC_HOST_ALIASES
    hosts = mcp._allowed_hosts()
    origins = mcp._allowed_origins()
    audiences = mcp_oauth.mcp_resource_audiences() | mcp_oauth.mcp_resource_audiences("v2")
    for host in ("treg.io", "www.treg.io", "www.treg.to"):
        assert hosts.count(host) == 0, host
        assert hosts.count(f"{host}:443") == 0, host
        assert origins.count(f"https://{host}") == 0, host
        assert origins.count(f"https://{host}:443") == 0, host
        assert all(host not in aud for aud in audiences), (host, audiences)


async def test_tools_by_name_stays_in_place_while_public_tool_pages_redirect(raw_client):
    assert len(LEGACY_PUBLIC_HOSTS) == 4
    assert not _is_public_web_redirect_path("/tools/by-name")
    assert not _is_public_web_redirect_path("/tools/by-name/example")
    for host in LEGACY_PUBLIC_HOSTS:
        r = await raw_client.get("/tools/by-name/example", headers={"host": host})
        assert r.status_code not in OFF_HOST_CODES, (host, r.status_code)
        assert "treg.to" not in r.headers.get("location", ""), host

        pub = await raw_client.get("/tools/crawl4ai", headers={"host": host})
        assert pub.status_code == 301, host
        assert pub.headers["location"] == "https://treg.to/tools/crawl4ai", host


async def test_enrich_arena_pages_redirect_while_assets_stay_in_place(raw_client):
    assert len(LEGACY_PUBLIC_HOSTS) == 4
    for host in LEGACY_PUBLIC_HOSTS:
        for path in ("/enrich-arena/leaderboard", "/enrich-arena/people-search-bench"):
            for method in ("GET", "HEAD"):
                r = await raw_client.request(method, path, headers={"host": host})
                assert r.status_code == 301, (host, method, path)
                assert r.headers["location"] == f"https://treg.to{path}", (host, method, path)

        for asset in ("/enrich-arena/arena.js", "/enrich-arena/arena.css", "/enrich-arena/bench.js"):
            r = await raw_client.get(asset, headers={"host": host})
            assert r.status_code not in OFF_HOST_CODES, (host, asset, r.status_code)
            assert "treg.to" not in r.headers.get("location", ""), (host, asset)
