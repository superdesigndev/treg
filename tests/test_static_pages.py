"""The hand-built pages under src/treg/web: what they ship, how they are cached, and the copy rule
that the catalog's size is read from the catalog, never typed."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from httpx import AsyncClient

from treg import page_media
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store

WEB = Path(__file__).resolve().parents[1] / "src" / "treg" / "web"
ROOT = WEB.parents[2]


async def test_tutorial_offers_current_docs_without_losing_the_walkthrough(clients: AsyncClient):
    page = await clients.get("/tutorial", follow_redirects=False)
    assert page.status_code == 200
    head, body = page.text.split("<body>", 1)
    assert 'href="/media/landing/launch-bar.css"' in head
    announcement, _ = body.split('<header class="top">', 1)
    assert announcement.strip().startswith('<aside class="launch-bar"')
    assert 'data-dismiss-key="treg_launch_bar_dismissed_docs_move"' in announcement
    assert 'href="https://docs.treg.to"' in announcement
    assert "Moved to docs.treg.to" in announcement
    assert 'src="/media/landing/launch-bar.js"' in announcement
    assert re.search(r'src="/tutorial\.js\?v=\d+"', page.text)
    for asset in ("launch-bar.css", "launch-bar.js"):
        assert (await clients.get(f"/media/landing/{asset}")).status_code == 200


async def test_docs_and_api_links_stay_distinct_outside_the_api_reference(clients: AsyncClient):
    for path in ("/pricing", "/docs"):
        page = await clients.get(path)
        assert page.status_code == 200
        docs = "/tutorial" if path == "/docs" else "https://docs.treg.to"
        header = page.text.split("</nav>", 1)[0]
        footer = page.text.split("<footer>", 1)[1]
        for links in (header, footer):
            assert f'href="{docs}"' in links, path
            assert 'href="/docs"' in links, path


async def test_static_pages_fill_the_catalog_size(clients: AsyncClient):
    endpoints, providers = catalog_store.headline_counts(catalog_store.load())
    for path in ("/", "/jev"):
        text = (await clients.get(path)).text
        assert f"{endpoints} " in text, path
    assert f"{providers} providers" in (await clients.get("/use-cases/seo-data-for-ai-agents")).text


async def test_static_page_revalidates_to_a_304(clients: AsyncClient):
    """Filling placeholders turned these pages from FileResponses into rendered HTML; the ETag
    keeps a browser's `no-cache` revalidation cheap, including an edge-weakened tag."""
    first = await clients.get("/jev")
    etag = first.headers["etag"]
    assert first.headers["cache-control"] == "no-cache"
    for sent in (etag, f"W/{etag}", f'"other", {etag}'):
        again = await clients.get("/jev", headers={"If-None-Match": sent})
        assert again.status_code == 304, sent
        assert again.content == b""
    assert (await clients.get("/jev", headers={"If-None-Match": '"other"'})).status_code == 200


@pytest.mark.parametrize(("path", "policy"), [
    ("/media/landing/gateway.js", "no-cache"),
    ("/media/og.png", "public, max-age=86400"),
])
async def test_media_cache_policy(clients: AsyncClient, path: str, policy: str):
    """Unversioned page media: code revalidates (a heuristic lifetime would pair stale scripts
    with new HTML), images keep a day like /logos."""
    r = await clients.get(path)
    assert r.status_code == 200, path
    assert r.headers["cache-control"] == policy
    if policy == "no-cache":
        again = await clients.get(path, headers={"If-None-Match": r.headers["etag"]})
        assert again.status_code == 304


def test_every_page_video_is_published():
    """Videos are not in Git, so a page naming one the manifest lacks would show nothing. Every
    key also sits under the bucket prefix picture housekeeping leaves alone."""
    named = set()
    for file in WEB.rglob("*"):
        if file.suffix in {".html", ".js"} and "dashboard" not in file.parts:
            named |= set(re.findall(r"media/([\w./-]+\.(?:mp4|webm|mov))\b", file.read_text("utf-8")))
    published = page_media.manifest()
    assert named - published.keys() == set()
    assert all(key.startswith(page_media.PREFIX) for key in published.values())


async def test_page_video_redirects_to_its_published_copy(clients: AsyncClient, monkeypatch):
    key = page_media.manifest()["ugc/tutorial.mp4"]
    for base, location in (("", f"/media-files/{key}"),
                           ("https://media.example/", f"https://media.example/{key}")):
        monkeypatch.setattr(get_settings(), "media_base_url", base)
        for method in (clients.get, clients.head):
            r = await method("/media/ugc/tutorial.mp4", follow_redirects=False)
            assert r.status_code == 302
            assert r.headers["location"] == location
            assert r.headers["cache-control"] == "public, max-age=300"


# A typed catalog size: "2,896 tools", "2,600+ data endpoints", "+ 2,867 more</b> tools", and any
# whole-catalog provider count ("60 providers", "60+ providers", "~80 providers"). Per-job figures
# ("3 providers, ranked", "16 providers") are facts about one capability and stay allowed.
_TYPED_ENDPOINTS = re.compile(r"\b\d{1,2},\d{3}\+?\s+(?:more\s+)?(?:[\w&;]+\s+){0,3}(?:tools|endpoints)\b", re.I)
_TYPED_PROVIDERS = re.compile(r"(?:~\s*\d+|\b\d+\+|\b[3-9]\d|\b\d{3,})\s+providers\b", re.I)


def _front_door_files() -> list[Path]:
    skip = {"dashboard", "vendor", "media"}
    files = [p for p in WEB.rglob("*") if p.suffix in {".html", ".js", ".md", ".txt"}
             and not skip & set(p.relative_to(WEB).parts)]
    return files + [ROOT / "README.md"]


def test_no_page_types_the_catalog_size():
    """AGENTS.md: the catalog changes weekly and every stale number is a lie. Six pages once
    disagreed with each other (and with the catalog) on how many tools there are. A served page
    says `{ENDPOINTS}` / `{PROVIDERS}` and the route fills it; copy that is not templated states
    no count at all."""
    hits = []
    for path in _front_door_files():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            plain = re.sub(r"<[^>]+>", "", line)
            for rx in (_TYPED_ENDPOINTS, _TYPED_PROVIDERS):
                hits += [f"{path.relative_to(ROOT)}:{n}: {m.group(0)}" for m in rx.finditer(plain)]
    assert not hits, "\n".join(hits)


def test_the_heading_is_whole_without_scripts():
    """A reader that runs no script (most AI crawlers, Google's first pass) once got "Turn into"
    on the home page."""
    text = (WEB / "landing.html").read_text(encoding="utf-8")
    h1 = re.search(r"<h1\b(?![^>]*\bhidden\b).*?</h1>", text, re.S).group(0)
    assert " ".join(re.sub(r"<[^>]+>", " ", h1).split()) == (
        "OpenRouter for agent tools Turn Claude Code, Codex and OpenClaw into an SEO expert")


def test_the_home_heading_markup_matches_what_its_script_writes():
    """The first role and the agent row are stated twice in landing.html, in the markup and in
    the script that rotates them. If they part, a visitor sees the heading change on load."""
    text = (Path(__file__).parent.parent / "src/treg/web/landing.html").read_text()
    first_role = re.search(r"const ROLES=\[\s*\{line:'([^']+)'", text).group(1)
    agents = re.findall(r"\{n:'([^']+)',\s*i:'([^']+)'\}", re.search(r"const AGENTS=\[(.*?)\];", text, re.S).group(1))
    h1 = re.search(r"<h1\b.*?</h1>", text, re.S).group(0)
    assert f'<span class="ri grad2 on">{first_role}</span>' in h1
    assert re.findall(r'<img src="/media/landing/assets/([^"]+)" alt="([^"]+)"', h1) == [(i, n) for n, i in agents]


async def test_claude_connector_and_plugin_pages_point_new_setups_at_team_mcp(clients: AsyncClient):
    from urllib.parse import quote

    base = get_settings().public_url.rstrip("/")
    connector = await clients.get("/connectors/claude")
    plugin = await clients.get("/plugins/claude")
    assert connector.status_code == 200 and plugin.status_code == 200
    assert "{CONNECTOR_URL}" not in connector.text and "{BASE}" not in connector.text
    assert "{BASE}" not in plugin.text
    expected_url = quote(f"{base}/mcp/", safe="")
    assert f"connectorUrl={expected_url}" in connector.text
    assert f"<code>{base}/mcp/</code>" in connector.text
    assert f"<code>{base}/mcp/v2/</code>" in connector.text
    assert "old OAuth grants no longer work" in connector.text
    assert "Reconnect at" in connector.text and "with <code>call</code>" in connector.text
    assert f"<code>{base}/mcp/</code>" in plugin.text


async def test_smart_router_landing(clients: AsyncClient):
    page = await clients.get("/smart-router")
    assert page.status_code == 200
    base = get_settings().public_url.rstrip("/")
    assert f'rel="canonical" href="{base}/smart-router"' in page.text
    assert f'property="og:url" content="{base}/smart-router"' in page.text
    sitemap = (await clients.get("/sitemap.xml")).text
    assert "/smart-router<" in sitemap
    assert "/treg-router<" not in sitemap
    legacy = await clients.get("/treg-router?case=phone-linkedin&ref=a%2Bb", follow_redirects=False)
    assert legacy.status_code == 308
    assert legacy.headers["location"] == "/smart-router?case=phone-linkedin&ref=a%2Bb"
    assert "Treg Smart Router" in page.text
    assert "Routing based on <em>real-time benchmark</em>" in page.text
    assert "Find GTM engineers at Series A companies in Sydney" in page.text
    demo = page.text.split('id="route-demo"', 1)[1].split("</section>", 1)[0]
    assert 'aria-label="Routing example"' in demo
    for step in ("Ask", "Connect", "Benchmark", "Route"):
        assert f">{step}</button>" in demo
    assert 'aria-label="People search by job title and company domain"' in demo
    assert 'src="/media/treg-router/routing-globe.js"' in page.text
    assert 'class="demo-globe"' in demo and 'id="demo-toggle"' not in demo
    assert 'id="rail"' in page.text and 'id="board"' in page.text
    assert 'id="agent"' not in page.text and "Vendor Intelligent benchmark" not in page.text
    home = await clients.get("/?home=v2")
    assert 'id="route-demo"' not in home.text
    for asset in ("/media/home-v2/benchmark.js", "/media/home-v2/benchmark.css"):
        assert asset in page.text and asset in home.text
    sections = ['id="platforms"', 'id="route-demo"', 'id="benchmarks"', 'id="tools"', 'id="pricing"']
    offsets = [page.text.index(section) for section in sections]
    assert offsets == sorted(offsets)
    assert "Connect to the best APIs &amp; tools at the best price." in page.text
    assert 'href="#platforms">Explore benchmarks' in page.text
    assert 'class="hero-key" href="/app?ref=treg-router">Get free API key' in page.text
    assert "#1 On people search bench" not in page.text
    comparison = page.text.split('id="platforms"', 1)[1].split("</section>", 1)[0]
    assert "Best quality, <em>Absurdly cheap</em>" in comparison
    assert 'src="/media/treg-router/price-quality.js"' in page.text
    assert comparison.index('class="price-quality"') < comparison.index('id="study-panel"')
    assert 'aria-label="Replay chart animation"' in comparison
    assert '<select id="study-tasks">' in comparison and 'for="study-tasks">Agent task' in comparison
    assert 'role="tablist"' not in comparison and 'id="study-inputs"' not in comparison
    assert 'class="mirror rulers"' not in comparison
    assert "Quality score" in comparison and "Cost per correct result" in comparison
    assert comparison.count('role="rowheader"') == 2
    assert ">Treg Router Pro</div>" in comparison and ">Clay</div>" in comparison
    assert 'id="study-vendor"' not in comparison and 'id="study-route"' not in comparison
    assert 'id="study-chart"' in page.text and 'id="export-study"' in page.text
    assert 'id="study-method"' in page.text and "Offline replay" in page.text
    endpoints, _ = catalog_store.headline_counts(catalog_store.load())
    assert f"{endpoints}</span> data &amp; tools" in page.text
    for slug in ("people", "linkedin", "google", "meta-ads", "app-store"):
        assert f'href="/catalog/{slug}"' in page.text
    footer = page.text.split('<footer class="site-foot">')[1].split("</footer>")[0]
    for link in ("/catalog", "https://docs.treg.to", "/docs", "/privacy", "/compare", "https://x.com/treg_ai"):
        assert f'href="{link}"' in footer
    assert 'href="/catalog"' in page.text and 'href="/app?ref=treg-router"' in page.text
    assert 'id="signin-scrim"' in page.text and 'src="/media/compare/signin.js"' in page.text
    assert "data:image" not in page.text
    for asset in set(re.findall(r'(?:src|href)="(/media/[^"]+)"', page.text)):
        assert (await clients.get(asset)).status_code == 200, asset
    cached = await clients.get("/smart-router", headers={"If-None-Match": page.headers["etag"]})
    assert cached.status_code == 304


async def test_smart_router_figures_are_in_the_html(clients: AsyncClient):
    """A reader that runs no script still gets the figures, and they are the snapshot's own."""
    page = (await clients.get("/smart-router")).text
    assert not re.search(r"\{ROUTER_[A-Z]+\}", page)
    base = get_settings().public_url.rstrip("/")
    snapshot = json.loads((WEB / "media/treg-router/benchmarks.json").read_text())
    # Nothing is added above the page's last section: the first screens keep their design.
    assert page.index('id="pricing"') < page.index('id="faq"') < page.index('id="results"')
    results = page.split('id="results"', 1)[1].split("</details>", 1)[0]
    assert results.count("<tr><th") == len(snapshot["comparison"])
    assert ('<tr><th scope="row">Phone number</th><td>LinkedIn</td><td><b>82.0</b> · $0.0612</td>'
            "<td><b>62.5</b> · $0.0257</td><td><b>58.0</b> · $0.91</td>"
            "<td>Firecrawl <b>73.5</b> · $1.273</td></tr>") in results
    assert "<td>n/a</td>" in results and "<b>63.3</b> · $0</td>" in results
    leaders = page.split('id="leaders"', 1)[1].split("</details>", 1)[0]
    assert leaders.count("</tr>") - 1 == sum(len(job["boards"]) for job in snapshot["jobs"])
    assert ('<td>Name + company domain</td><td>27</td><td><a href="/tools/anymailfinder">Anymail Finder</a></td>'
            "<td><b>55.7</b></td><td>$0.0086 <small>per right answer</small></td><td>1,330</td>") in leaders
    data = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S).group(1))
    kinds = {node["@type"]: node for node in data["@graph"]}
    assert set(kinds) == {"WebPage", "BreadcrumbList", "Dataset", "FAQPage"}
    assert kinds["WebPage"]["url"] == f"{base}/smart-router"
    assert kinds["Dataset"]["distribution"][0]["contentUrl"] == f"{base}/media/treg-router/benchmarks.json"
    assert kinds["Dataset"]["temporalCoverage"] == "2026-12"
    # The structured FAQ is the visible one, word for word.
    faq = page.split('id="faq"', 1)[1].split("</section>", 1)[0]
    questions = kinds["FAQPage"]["mainEntity"]
    assert len(questions) == faq.count("<h3>") == 5
    for question in questions:
        assert f"<h3>{question['name']}</h3>" in faq
        assert "{" not in question["acceptedAnswer"]["text"]
    assert "on 8 of 9 task and input pairs and tied on 1" in questions[4]["acceptedAnswer"]["text"]
    assert "charges nothing and can be sent again" in questions[1]["acceptedAnswer"]["text"]


async def test_smart_router_header_follows_session(clients: AsyncClient, monkeypatch):
    from treg.routers import web

    async def signed_in(token, db):
        return object() if token == "signed-in" else None

    monkeypatch.setattr(web, "user_from_session", signed_in)
    anonymous = await clients.get("/smart-router")
    assert ">Sign in</a>" in anonymous.text and ">Setup</a>" in anonymous.text
    assert anonymous.text.count('class="btn dark agent-setup" href="/app?ref=treg-router"') == 1
    assert 'class="btn dark vendor-cta" href="/app?ref=treg-router"' in anonymous.text
    page = await clients.get("/smart-router", headers={
        "Cookie": "treg_session=signed-in", "If-None-Match": anonymous.headers["etag"],
    })
    assert page.status_code == 200 and 'href="/app">Open dashboard</a>' in page.text
    assert ">Sign in</a>" not in page.text and ">Setup</a>" not in page.text
    assert page.text.count('class="btn dark agent-setup" href="/app"') == 1
    assert 'class="btn dark vendor-cta" href="/app"' in page.text
    assert "Cookie" in page.headers["vary"] and "private" in page.headers["cache-control"]


async def test_smart_router_orbit_marks(clients: AsyncClient):
    """The first screen loads a single compact set of icons, including every benchmark vendor."""
    response = await clients.get("/media/treg-router/orbit-marks.json")
    assert response.status_code == 200
    marks = response.json()
    vendors = json.loads((WEB / "media/treg-router/benchmarks.json").read_text())["names"]
    assert vendors.keys() <= marks.keys(), "Regenerate with frontend/scripts/build-router-marks.mjs"
    assert all(src.startswith("data:image/webp;base64,UklGR") for src in marks.values())
    assert len(response.content) < 100_000


async def test_smart_router_benchmark_snapshot(clients: AsyncClient):
    response = await clients.get("/media/treg-router/benchmarks.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    snapshot = response.json()
    assert [task["cap"] for task in snapshot["jobs"]] == [
        "people.email.find", "people.email.find.personal", "people.phone.find",
        "people.enrich", "people.search",
        "companies.search", "companies.enrich",
    ]
    catalog = catalog_store.load()
    for task in snapshot["jobs"]:
        assert catalog.by_id["treg." + task["cap"]]["kind"] == "routed"
        assert task["boards"]
        for board in task["boards"]:
            rows = board["rows"]
            vendors = {r["v"] for r in rows}
            assert "treg" not in vendors
            assert len(vendors) == len(rows) == min(10, board["tested"]) > 0
            assert [r["s"] for r in rows] == sorted((r["s"] for r in rows), reverse=True)
            for row in rows:
                assert row["v"] in snapshot["names"]
                assert (WEB / "logos" / (row["v"] + ".svg")).is_file()
                ep = catalog.by_id[row["e"]]
                assert ep["provider"] == row["v"] == catalog_store.provider_for_id(row["e"])
                assert row["n"] > 0 and (row["c"] is None or row["c"] >= 0)
            for dim in board["dims"]:
                for segment in dim["segs"]:
                    assert {vendor for vendor, score in segment["c"]} <= vendors
    # Launch demo uses the intersection of the AU and software cohorts.
    # Check the actual right/wrong counts, not the four-provider plain-text board.
    demo = snapshot["routingExample"]
    assert (demo["countryCases"], demo["industryCases"], demo["cases"]) == (73, 388, 15)
    assert [(row["v"], row["s"]) for row in demo["rows"]] == [
        ("getleadsio", 86.7), ("contactout", 73.3), ("leadocean", 73.3), ("fiber-ai", 66.7),
        ("companyenrich", 60.0), ("hunter", 60.0), ("findymail", 53.3), ("leadmagic", 53.3),
        ("lusha", 53.3), ("wiza", 53.3),
    ]
    for row in demo["rows"]:
        assert row["s"] == round(100 * (row["right"] - row["wrong"]) / demo["cases"], 1)
        assert row["e"] in catalog.by_id and row["v"] in snapshot["names"]
        assert (WEB / "logos" / (row["v"] + ".svg")).is_file()
    top = demo["rows"][0]
    assert (top["au"], top["it"], top["headcount"], top["c"]) == (65.8, 72.9, 75, 0.0034)
    email = snapshot["jobs"][0]["boards"][0]
    assert email["rows"][0]["e"] == "anymailfinder.people.email.find"
    assert email["rows"][0]["s"] == 55.7
    assert email["rows"][0]["c"] == 0.0086
    assert [d["l"] for d in email["dims"]] == ["country", "industry"]


def test_smart_router_platform_comparison():
    rows = json.loads((WEB / "media/treg-router/benchmarks.json").read_text())["comparison"]
    assert len({(row["task"], row["input"]) for row in rows}) == len(rows) == 9
    assert len({row["task"] for row in rows}) == 5
    assert len({row["id"] for row in rows}) == len(rows)
    phone = next(row for row in rows if row["id"] == "phone-linkedin")
    assert phone["best"] == {"score": 82.0, "cost": 0.0612}
    assert phone["default"] == {"score": 62.5, "cost": 0.0257}
    assert phone["competitors"]["Monid"] == {"score": 64.5, "cost": 0.187}
    featured = next(row for row in rows if row["id"] == "people-linkedin")
    assert featured["route"] == ["HarvestAPI", "BlitzAPI"]
    assert featured["best"] == {"score": 96.7, "cost": 0.0065}
    assert featured["competitors"]["Clay"] == {"score": 96.7, "cost": 0.05}
    assert sum(row["best"]["cost"] < row["competitors"]["Clay"]["cost"] for row in rows) == 6
    for row in rows:
        assert set(row["competitors"]) == {
            "Apollo", "Clay", "Composio", "Deepline", "Exa", "Firecrawl", "FullEnrich", "Monid",
        }
        assert row["route"]
        assert ("default" in row) == bool(row.get("defaultRoute"))
        if "default" not in row:
            assert (row["task"], row["input"]) == ("People enrichment", "LinkedIn")
        for result in [row["best"], row.get("default", row["best"]), *row["competitors"].values()]:
            assert -100 <= result["score"] <= 100
            assert result["cost"] >= 0
    for strategy, expected in [("best", (7, 2, 0)), ("default", (1, 1, 7))]:
        gaps = [
            row.get(strategy, row["best"])["score"] - max(r["score"] for r in row["competitors"].values())
            for row in rows
        ]
        assert (sum(g > 0 for g in gaps), gaps.count(0), sum(g < 0 for g in gaps)) == expected
