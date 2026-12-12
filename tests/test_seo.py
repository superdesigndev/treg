"""Crawler-facing surfaces: robots.txt, sitemap.xml, HEAD, template substitution and redirects.

These are easy to break silently: nothing in the app fails when a sitemap starts listing a
renamed route, and nobody notices until traffic does. So the sitemap test
walks every URL it publishes rather than spot-checking, and the host tests assert on
`public_url` rather than on the literal treg.to: a self-hosted registry must advertise itself.
"""

from __future__ import annotations

import html as _html
import json
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import pytest
from httpx import AsyncClient

from treg.config import get_settings
from treg.routers.web import _SITEMAP_PAGES, _USE_CASES


SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def _base() -> str:
    return get_settings().public_url.rstrip("/")


def _locs(xml: str) -> list[str]:
    return [e.text or "" for e in ET.fromstring(xml).iter(f"{SITEMAP_NS}loc")]


# --------------------------------------------------------------------------------------- robots


async def test_robots_txt_keeps_crawlers_out_of_what_costs_or_gates(clients: AsyncClient):
    """The metered proxy and the authenticated app are the two that actually matter: one bills per
    request, the other has nothing to show a crawler."""
    body = (await clients.get("/robots.txt")).text
    for path in ("/app", "/call/", "/login", "/oauth/", "/docs/api"):
        assert f"Disallow: {path}" in body, path
    assert "Disallow: /catalog" not in body   # the catalog is the whole point of indexing us


# -------------------------------------------------------------------------------------- sitemap

async def test_sitemap_is_valid_xml_on_the_public_host(clients: AsyncClient):
    r = await clients.get("/sitemap.xml")
    assert r.status_code == 200, r.text
    assert "xml" in r.headers["content-type"]
    locs = _locs(r.text)
    assert len(locs) > 50, "the catalog shelves should dominate the sitemap"
    assert all(u.startswith(_base() + "/") or u == _base() + "/" for u in locs), locs[:3]
    assert f"{_base()}/" in locs
    assert f"{_base()}/catalog" in locs
    assert any(u.startswith(f"{_base()}/catalog/") for u in locs)


async def test_every_sitemap_url_answers_200(clients: AsyncClient):
    """The test that earns its keep: rename a route and the sitemap starts publishing 404s, with
    nothing else in the suite noticing. Walks a sample of the catalog pages plus every static one,
    since 88 full renders would dominate the suite's runtime."""
    locs = _locs((await clients.get("/sitemap.xml")).text)
    static = [u for u in locs if not u.startswith(f"{_base()}/catalog/")]
    shelves = [u for u in locs if u.startswith(f"{_base()}/catalog/")][:5]
    for url in static + shelves:
        path = url[len(_base()):] or "/"
        r = await clients.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code} (listed in sitemap.xml)"


async def test_sitemap_redirects_from_a_legacy_host(clients: AsyncClient):
    """A sitemap served on treg.superdesign.dev but full of treg.to URLs is a cross-submission a
    crawler may discard wholesale. Send it to the canonical copy instead."""
    for path in ("/robots.txt", "/sitemap.xml"):
        r = await clients.get(path, headers={"Host": "treg.superdesign.dev"},
                              follow_redirects=False)
        assert r.status_code == 301, path
        assert r.headers["location"] == f"{_base()}{path}"


# ------------------------------------------------------------------------------------------ HEAD

async def test_head_is_answered_wherever_get_is(clients: AsyncClient):
    """FastAPI's APIRoute never adds HEAD to a GET route, so every page 405'd on the probe crawlers
    and link unfurlers send first. api.py widens them all in one pass after registration."""
    for path in ("/", "/tutorial", "/llms.txt", "/favicon.svg", "/support",
                 "/robots.txt", "/sitemap.xml", "/catalog", "/meta"):
        r = await clients.head(path)
        assert r.status_code == 200, f"HEAD {path} -> {r.status_code}"
        assert r.content == b"", path


async def test_head_is_still_refused_where_there_is_no_get(clients: AsyncClient):
    """The widening must be surgical: a POST-only route keeps refusing HEAD."""
    assert (await clients.head("/tool-requests")).status_code == 405


# --------------------------------------------------------------------------------- catalog pages

async def test_the_json_catalog_routes_still_answer_json(clients: AsyncClient):
    """`/catalog/<slug>` sits in front of these. Registration order keeps them matching first, and
    if that ever changes the dashboard and every CLI break at once."""
    for path in ("/catalog/platforms", "/catalog/platforms/google", "/catalog/search?q=backlinks",
                 "/catalog/endpoints/moz.web.url.metrics"):
        r = await clients.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("application/json"), path
    # These two ARE valid URLs, claimed by the JSON routes registered before `/catalog/{slug}`.
    # What must never happen is the page route swallowing one and serving HTML to the dashboard.
    for slug in ("platforms", "search"):
        r = await clients.get(f"/catalog/{slug}")
        assert r.headers["content-type"].startswith("application/json"), slug


@pytest.mark.parametrize("slug", ["endpoints", "examples", "not-a-platform"])
async def test_unknown_slugs_404(clients: AsyncClient, slug: str):
    """`endpoints` and `examples` reach the page route (their JSON siblings need a trailing id), so
    only the reserved-word guard stops them rendering a nonsense shelf."""
    assert (await clients.get(f"/catalog/{slug}")).status_code == 404


# ------------------------------------------------------------------------------------------ docs

async def test_widening_head_did_not_leak_into_the_public_schema(clients: AsyncClient):
    """Adding HEAD to every GET route gave FastAPI a second operation per path — 58 duplicate
    entries in openapi.json, each with a duplicate operation id. Only the /call proxy, which
    declares HEAD itself, should have one."""
    paths = (await clients.get("/openapi.json")).json()["paths"]
    with_head = [p for p, ops in paths.items() if "head" in ops]
    assert with_head == ["/call/{rest}"], with_head


async def test_every_openapi_operation_has_its_own_id(clients: AsyncClient):
    """FastAPI gives a multi-method route one operation id for every method it declares, taken from
    whichever method the set yields first, so the /call relay published seven operations under one
    id. Code generators key on it; each operation must be distinct."""
    paths = (await clients.get("/openapi.json")).json()["paths"]
    ids = [op["operationId"] for ops in paths.values() for op in ops.values()]
    assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})
    assert paths["/call/{rest}"]["post"]["operationId"] == "call_tool_call__rest__post"


def test_no_shelf_is_published_that_the_app_grid_hides():
    """Adding a platform is a data-only change — drop the YAML in and it appears on both sides. The
    one way that breaks: `catalog_store` auto-registers a platform with no `platforms:` entry in
    capabilities.yaml as `category: "Other"` (domain/catalog/store.py, `platforms.setdefault`), and the
    dashboard's `platCategories` skips `Other` outright (`if(c==='Other') continue`). The shelf page
    would still render and the sitemap would still publish it — but nothing in the app's own grid
    would link to it. Give the new platform a label and category in capabilities.yaml.
    """
    from treg.routers.catalog import _platform_rows
    orphans = [r["slug"] for r in _platform_rows() if r["category"] == "Other"]
    assert not orphans, (
        f"{orphans} have endpoints but no capabilities.yaml `platforms:` entry — the sitemap will "
        "publish /catalog/<slug> for each while the app's tile grid hides them")


# Every page the sitemap publishes, the ad landing pages, and the agent-facing text files.
_TEMPLATED_PATHS = sorted(
    {path for path, _, _ in _SITEMAP_PAGES}
    | {f"/use-cases/{slug}" for slug in _USE_CASES}
    | {"/robots.txt", "/skill.md", "/llms.txt", "/.well-known/skills/treg/SKILL.md", "/integrate.md",
       "/tutorial.md", "/quickstart.md", "/vendor-listing", "/contact", "/help"})


async def test_no_page_ships_an_unsubstituted_base(clients: AsyncClient):
    """`{BASE}` reaching a browser means a canonical or og:url is pointing at nothing, and an
    unfilled `{ENDPOINTS}` or `{PROVIDERS}` puts a template on the front door."""
    for path in _TEMPLATED_PATHS:
        r = await clients.get(path)
        assert r.status_code == 200, (path, r.status_code)
        for placeholder in ("{BASE}", "{ENDPOINTS}", "{PROVIDERS}"):
            assert placeholder not in r.text, (path, placeholder)


@pytest.mark.parametrize("source", ["/llms.txt", "/skill.md"])
async def test_every_document_an_agent_file_links_answers(clients: AsyncClient, source: str):
    """llms.txt once promised Markdown twins of three index pages that were never built, and agents
    following it got 404s. Any `.md` or `.txt` it or the skill links must exist."""
    text = (await clients.get(source)).text
    paths = {url[len(_base()):] for url in re.findall(r"https?://[^\s`\"')<>\]*]+\.(?:md|txt)\b", text)
             if url.startswith(_base() + "/")}
    assert paths, source
    for path in sorted(paths):
        r = await clients.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code} (linked from {source})"


# ------------------------------------------------------------------------------------ redirects

async def test_indexnow_key_is_served_from_the_root(clients: AsyncClient):
    from treg.routers.web import INDEXNOW_KEY
    r = await clients.get(f"/{INDEXNOW_KEY}.txt")
    assert r.status_code == 200 and r.text == INDEXNOW_KEY


async def test_grok_bot_redirects_to_grokbot(clients: AsyncClient):
    """/agents/grok-bot and /agents/grok-bot.md 301 to /grokbot: the launch page is the
    primary destination for "Grok Bot" clicks."""
    r = await clients.get("/agents/grok-bot", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "/grokbot"
    r = await clients.get("/agents/grok-bot.md", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "/grokbot"


# ----------------------------------------------------------------------- Day-1 SEO & AEO guards


async def test_compare_hub_serves_markdown_twin(clients: AsyncClient):
    from treg import compare_pages as cp

    base = _base()
    hub = await clients.get("/compare")
    assert hub.status_code == 200
    assert f'<link rel="alternate" type="text/markdown" href="{base}/compare.md"/>' in hub.text

    md = await clients.get("/compare.md")
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert md.headers.get("x-robots-tag") == "noindex"
    assert md.text.startswith("# How treg compares")
    for key in cp.COMPETITORS:
        assert f"{base}/compare/{cp.page_slug(key)}.md" in md.text, key


@pytest.mark.parametrize("path, alt_path", [
    ("/tutorial", "/tutorial.md"),
    ("/rea-growth", "/rea-growth.md"),
    ("/", "/llms.txt"),
    ("/?home=v2", "/llms.txt"),
])
async def test_markdown_alternate_links_exist_and_resolve(clients: AsyncClient, path: str, alt_path: str):
    base = _base()
    page = await clients.get(path)
    assert page.status_code == 200, path
    expected = f'<link rel="alternate" type="text/markdown" href="{base}{alt_path}"/>'
    assert expected in page.text, path
    alt = await clients.get(alt_path)
    assert alt.status_code == 200, alt_path


@pytest.mark.parametrize("path, expected_h1", [
    ("/rea-seo", "Reverse Engineer Any Brand's SEO"),
    ("/rea-growth", "Copy how Lovable grows"),
    ("/people-search", "Claude for people search."),
    ("/aeo", "The AEO workflow for Claude Code, Codex, OpenClaw and Hermes"),
    ("/ai-seo", "The AI SEO playbook with Claude Code"),
    ("/leads-signals", "Claude for Monitor Leads Signal"),
    ("/tutorial", "Hands-on treg tutorial: search, price, and call agent tools"),
    ("/?home=v2", "One API to supercharge your agent"),
])
async def test_pre_js_h1_is_single_and_cleanly_spaced(clients: AsyncClient, path: str, expected_h1: str):
    r = await clients.get(path)
    assert r.status_code == 200, path
    h1s = re.findall(r"<h1\b[^>]*>(.*?)</h1>", r.text, re.S | re.I)
    assert len(h1s) == 1, (path, len(h1s))
    plain = " ".join(_html.unescape(re.sub(r"<[^>]+>", "", h1s[0])).split())
    assert plain == expected_h1, (path, plain)
    if path == "/aeo":
        assert "The AEO workflow<br>" in h1s[0]


async def test_tutorial_pre_js_ssr_has_sections_and_links(clients: AsyncClient):
    r = await clients.get("/tutorial")
    assert r.status_code == 200
    assert "<h2" in r.text
    for href in ("/catalog", "/docs", "/pricing", "/tutorial.md", "/llms.txt"):
        assert f'href="{href}"' in r.text, href


@pytest.mark.parametrize("path, required_types", [
    ("/tutorial", {"TechArticle", "BreadcrumbList"}),
    ("/aeo", {"TechArticle", "SoftwareApplication", "BreadcrumbList"}),
    ("/rea-seo", {"TechArticle", "SoftwareApplication", "BreadcrumbList"}),
    ("/rea-growth", {"TechArticle", "SoftwareApplication", "BreadcrumbList"}),
    ("/people-search", {"SoftwareApplication", "BreadcrumbList"}),
    ("/leads-signals", {"SoftwareApplication", "BreadcrumbList"}),
])
async def test_pillar_pages_emit_valid_json_ld(clients: AsyncClient, path: str, required_types: set[str]):
    base = _base()
    html = (await clients.get(path)).text
    raw_blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    assert raw_blocks, path
    blocks = [json.loads(b) for b in raw_blocks]
    types = {b.get("@type") for b in blocks}
    assert required_types <= types, (path, types)
    for block in blocks:
        serialized = json.dumps(block)
        assert "{BASE}" not in serialized, path
        if block.get("@type") in ("TechArticle", "SoftwareApplication"):
            assert block["url"] == f"{base}{path}"
            assert block["publisher"] == {"@type": "Organization", "name": "Treg", "url": f"{base}/"}
        if block.get("@type") == "TechArticle":
            assert block.get("dateModified") == "2026-12-09", (path, block.get("dateModified"))


@pytest.mark.parametrize("path", ["/rea-seo", "/rea-growth", "/tutorial"])
async def test_pillar_pages_carry_valid_og_image(clients: AsyncClient, path: str):
    html = (await clients.get(path)).text
    match = re.search(r'<meta property="og:image" content="([^"]+)"', html)
    assert match, path
    img_url = match.group(1)
    assert img_url.startswith(_base() + "/"), (path, img_url)
    rel = urlsplit(img_url).path
    r = await clients.get(rel)
    assert r.status_code == 200, (path, rel)
    assert r.headers["content-type"].startswith("image/"), (path, rel)


async def test_sitemap_populates_lastmod_and_excludes_plain_vendor_listing(clients: AsyncClient):
    xml = (await clients.get("/sitemap.xml")).text
    root = ET.fromstring(xml)
    urls = list(root.findall(f"{SITEMAP_NS}url"))
    assert len(urls) > 100
    missing = []
    bad = []
    locs = []
    for u in urls:
        loc = u.findtext(f"{SITEMAP_NS}loc") or ""
        lm = u.findtext(f"{SITEMAP_NS}lastmod")
        locs.append(loc)
        if not lm:
            missing.append(loc)
        elif not re.fullmatch(r"\d{4}-\d{2}-\d{2}", lm):
            bad.append((loc, lm))
    assert not missing, f"{len(missing)} sitemap URLs missing <lastmod>: {missing[:5]}"
    assert not bad, bad
    assert f"{_base()}/vendor-listing" not in locs
    assert (await clients.get("/vendor-listing")).status_code == 200


@pytest.mark.parametrize("path", ["/docs", "/aeo", "/rea-growth", "/leads-signals", "/tutorial", "/rea-seo"])
async def test_meta_descriptions_fit_serp_limit(clients: AsyncClient, path: str):
    html = (await clients.get(path)).text
    match = re.search(r'<meta name="description" content="([^"]*)"', html)
    assert match, path
    desc = _html.unescape(match.group(1))
    assert 50 <= len(desc) <= 155, (path, len(desc), desc)


async def test_hub_cross_links_cover_claude_setup_and_follower_analysis(clients: AsyncClient):
    claude = (await clients.get("/agents/claude")).text
    assert 'href="/connectors/claude"' in claude
    assert 'href="/plugins/claude"' in claude
    use_cases = (await clients.get("/use-cases")).text
    assert 'href="/follower-analysis"' in use_cases
