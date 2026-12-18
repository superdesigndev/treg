"""The /benchmark pages and badges: they render the published numbers, exist only where treg.to
serves them, never show private fields, and answer unknown slugs without an error page leak."""

from __future__ import annotations

import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET

from httpx import ASGITransport, AsyncClient
from PIL import Image

from treg import benchmark_compare as bc
from treg import benchmark_pages as bp
from treg.api import app
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.routers import benchmark as route

PAGES = ["/benchmark", "/benchmark/compare", *(f"/benchmark/{s}" for s in bp.BOARDS), "/benchmark/vendors/anymailfinder"]


def _ld(html: str) -> list[dict]:
    return [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


async def _get(path: str):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://treg.to") as c:
        return await c.get(path)


async def test_pages_render():
    base = get_settings().public_url.rstrip("/")
    for path in PAGES:
        r = await _get(path)
        assert r.status_code == 200, path
        html = r.text
        assert len(re.findall(r"<h1[ >]", html)) == 1, path
        assert f'<link rel="canonical" href="{base}{path}"/>' in html, path
        assert 'property="og:image"' in html, path
        assert _ld(html), path
        assert "/sitetrack.js" in html and "/click-id.js" in html, path


async def test_pages_have_their_own_share_card():
    for path, card in (("/benchmark", "/media/og/benchmark.jpg"),
                       ("/benchmark/work-email", "/media/og/benchmark/work-email.jpg"),
                       ("/benchmark/vendors/anymailfinder", "/media/og/benchmark/vendors/anymailfinder.jpg")):
        html = (await _get(path)).text
        assert re.search(r'property="og:image" content="[^"]*' + re.escape(card) + '"', html), path


async def test_personal_email_title_on_pages_and_shared_badges():
    badge = "/benchmark/badge/sixtyfour/personal-email.svg"
    for path, label in (("/benchmark", "Example · Personal Email"),
                        ("/benchmark/personal-email", "<h1>Personal Email</h1>"),
                        ("/benchmark/vendors/sixtyfour", "1st in Personal Email"),
                        (badge, "Personal Email"), (badge + "?style=strip", "Personal Email")):
        html = (await _get(path)).text
        assert label in html and "person email" not in html.lower(), path


async def test_board_numbers_match_data():
    html = (await _get("/benchmark/work-email")).text
    assert "55.7" in html and "$0.0086" in html and "1,331" in html


def test_answer_cells_follow_legend_order():
    grid = ET.fromstring(route._cells(72, 12, "score-grid"))
    assert [cell.get("class") for cell in grid] == ["r"] * 72 + ["w"] * 12 + [""] * 16
    assert grid.get("aria-label") == "72 right, 12 wrong, 16 no answer, out of 100"


def _assert_answer_tip(markup: str, vendor: str):
    grid = ET.fromstring(markup)
    colors = [cell.get("class") for cell in grid]
    assert grid.get("data-answer-vendor") == bp.name(vendor)
    assert grid.get("data-counts") == " ".join(str(colors.count(c)) for c in ("r", "w", ""))


async def test_board_answer_tips_match_each_vendor_and_input():
    for slug in bp.BOARDS:
        for board in bp.boards(slug):
            html = (await _get(f"/benchmark/{slug}?input={board.input_slug}")).text
            grids = re.findall(r'<div class="strip".*?</div>', html)
            for markup, row in zip(grids, board.rows, strict=True):
                _assert_answer_tip(markup, row.vendor)


async def test_vendor_answer_tips_are_only_on_result_grids():
    for vendor in bp.vendors():
        html = (await _get(f"/benchmark/vendors/{vendor}")).text
        grids = re.findall(r'<div class="matrix sm".*?</div>', html)
        assert len(grids) == html.count("data-answer-vendor=") > 0
        for markup in grids:
            _assert_answer_tip(markup, vendor)


async def test_input_switch():
    html = (await _get("/benchmark/phone?input=name-company-domain")).text
    assert re.search(r'aria-current="true"[^>]*>Name \+ company domain<', html)


async def test_company_search_uses_the_current_cloud_icon_in_both_places():
    html = (await _get("/benchmark/company-search")).text
    path = "/media/benchmark/board-pixels.svg"
    sprite = (await _get(path)).content
    version = hashlib.sha256(sprite).hexdigest()[:10]
    assert ET.fromstring(sprite).find(".//*[@id='cloud']") is not None
    assert html.count(f'href="{path}?v={version}#cloud"') == 2


async def test_board_examples_follow_every_published_input():
    sources = {
        "name-company-domain": ("Maya Ortiz", "northwind.io"),
        "linkedin-url": ("linkedin.com/in/maya-ortiz",),
        "job-title-company-domain": ("Head of Design", "northwind.io"),
        "company-domain": ("northwind.io",),
        "job-title-no-company": ("Head of Design",),
        "search-description": ("Design leaders at Northwind",),
        "personal-email": ("maya.ortiz@example.com",),
        "work-email": ("maya.ortiz@northwind.io",),
        "structured-filters": ("Cloud hosting", "Seattle"),
    }
    for slug in bp.BOARDS:
        options = bp.boards(slug)
        urls = [f"/benchmark/{slug}" + (f"?input={b.input_slug}" if i else "") for i, b in enumerate(options)]
        for url, board in zip(urls, options, strict=True):
            html = (await _get(url)).text
            intro = html.split('<div class="board-intro">')[1].split('<div class="awards">')[0]
            assert f'data-test="{slug}"' in intro
            assert route._EXAMPLES[slug][1][1] in intro
            source = intro.split('<div class="demo-source">')[1].split('</div>')[0]
            assert tuple(re.findall(r'</svg>([^<]+)</span>', source)) == sources[board.input_slug]
            lede = intro.split('<p class="lede">')[1].split('</p>')[0]
            assert _ld(html)[0]["description"].startswith(lede)
            if len(options) == 1:
                assert 'class="only-input"' in intro and board.input_label in intro
                assert '<nav' not in intro
            else:
                nav = intro.split('<nav class="seg"')[1].split('</nav>')[0]
                assert re.findall(r'href="([^"]+)"', nav) == urls
                assert re.findall(r'href="([^"]+)" aria-current="true"', nav) == [url]


async def test_rows_link_to_vendor_pages():
    html = (await _get("/benchmark/work-email")).text
    assert 'href="/benchmark/vendors/anymailfinder"' in html


async def test_share_preview_loads_badge_from_this_host():
    base = get_settings().public_url.rstrip("/")
    html = (await _get("/benchmark/vendors/anymailfinder")).text
    v = bp.version()
    assert f'class="badge-img" src="/benchmark/badge/anymailfinder/work-email.svg?v={v}"' in html
    assert f'data-light="{base}/benchmark/badge/anymailfinder/work-email.svg"' in html


async def test_badge_svg():
    r = await _get("/benchmark/badge/anymailfinder/work-email.svg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert "max-age=3600" in r.headers["cache-control"]
    ET.fromstring(r.text)
    assert "#181c1a" in (await _get("/benchmark/badge/surfe/phone.svg?theme=dark")).text
    strip = ET.fromstring((await _get("/benchmark/badge/anymailfinder/work-email.svg?style=strip")).text)
    assert (strip.get("width"), strip.get("height")) == ("222", "254")


async def test_unknowns():
    assert (await _get("/benchmark/nope")).status_code == 404
    assert (await _get("/benchmark/vendors/nope")).status_code == 404
    assert (await _get("/benchmark/work-email?input=nope")).status_code == 404
    r = await _get("/benchmark/badge/nope/work-email.svg")
    assert r.status_code == 200 and "#" not in r.text.split("<title>")[1].split("</title>")[0]
    assert (await _get("/benchmark/badge/anymailfinder/work-email.png")).status_code == 404


async def test_self_hosted_404(monkeypatch):
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://registry.example.internal")
    get_settings.cache_clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            for path in [*PAGES, "/benchmark/badge/anymailfinder/work-email.svg", "/benchmark/compare/share.jpg"]:
                assert (await c.get(path)).status_code == 404, path
            assert "/benchmark" not in (await c.get("/sitemap.xml")).text
    finally:
        get_settings.cache_clear()


async def test_no_private_fields_in_html():
    for path in PAGES:
        html = (await _get(path)).text
        for word in ("vcost", "percase", "tok", "usage"):
            assert f'"{word}"' not in html, (path, word)


async def test_sitemap_lists_benchmark():
    xml = (await _get("/sitemap.xml")).text
    assert "/benchmark/compare<" in xml
    assert "/benchmark/work-email<" in xml and "/benchmark/vendors/anymailfinder<" in xml


async def test_home_example_names_no_real_vendor():
    html = (await _get("/benchmark")).text
    exam = html.split('class="exam"')[1].split("</section>")[0]
    assert "/logos/" not in exam
    assert not [v for v in bp.vendors() if re.search(rf"\b{re.escape(bp.name(v))}\b", exam)]


def _dialog(html: str) -> str:
    return html.split('<dialog class="share"')[1].split("</dialog>")[0]


async def test_first_share_window_is_the_best_result_and_the_hero_opens_it():
    html = (await _get("/benchmark/vendors/sixtyfour")).text
    first = _dialog(html)
    dialog_id = first.split('id="')[1].split('"')[0]
    assert "· 1st</span>" in first.split("</h3>")[0]
    best = html.split('class="best"')[1].split("</section>")[0]
    assert f'data-open="{dialog_id}"' in best and "Share this badge" in best
    assert "Share your result" not in html


async def test_share_buttons_only_for_top_ten_places():
    for v in ("sixtyfour", "aiark", "tomba"):
        html = (await _get(f"/benchmark/vendors/{v}")).text
        ranked = [x for x in bp.vendor_badges(v) if x.kind == "rank"]
        table = html.split('<div class="tests" data-rows>')[1].split('<p class="mono legend">')[0]
        assert html.count('<dialog class="share"') == len(ranked)
        assert table.count('class="btn sh"') == len(ranked)
        for x in bp.vendor_badges(v):
            if x.kind != "rank":
                assert f'id="share-{x.board.slug}-{x.board.input_slug}"' not in html


async def test_share_window_shows_the_post_only_on_the_social_tab():
    panel = _dialog((await _get("/benchmark/vendors/anymailfinder")).text)
    assert 'class="post" data-only="post"' in panel and panel.count('data-only="post"') == 3
    assert '<form method="dialog"' in panel


async def test_vendor_page_leads_with_the_best_result():
    html = (await _get("/benchmark/vendors/sixtyfour")).text
    best = html.split('class="best"')[1].split("</section>")[0]
    first = best.split('class="highlight"')[1]
    assert 'aria-hidden="false"' in first
    assert '1st in People enrich out of 13 vendors' in first
    assert "89.0</b> net field score" in first and "10.7 points ahead of 2nd" in first
    assert 'href="/benchmark/people-enrich?input=name-company-domain"' in best
    assert 'class="plaque won"' in best and 'src="/media/benchmark/podium-cup.svg"' in best
    assert f'src="/benchmark/badge/sixtyfour/people-enrich.svg?input=name-company-domain&amp;v={bp.version()}"' in _dialog(html)


async def test_vendor_header_counts_wins_by_test_and_badges_by_input():
    html = (await _get("/benchmark/vendors/sixtyfour")).text
    header = html.split('<header class="vtop">')[1].split("</header>")[0]
    assert "5<small>/7</small>" in header
    assert "4</b> tests led" in header
    assert "8</b> badges earned" in header
    assert 'class="badge-controls"' in html
    assert html.count('class="highlight"') == 8


def test_vendor_showcase_pairs_every_card_with_its_rankings_and_share_dialog():
    for vendor in bp.vendors():
        badges = bp.vendor_badges(vendor)
        top = badges[0]
        featured = [x for x in badges if x.kind == "rank" and x.month == top.month] if top.kind == "rank" else [top]
        hero = route._vendor_hero(badges)
        assert ('class="badge-controls"' in hero) == (len(featured) > 1)
        assert hero.count('class="plaque ') == len(featured)
        inputs = re.findall(r'<span class="via">via</span> ([^<]+)</span>', hero)
        assert inputs == [route.e(x.board.input_label) for x in featured]
        assert hero.count('aria-hidden="false"') == 1
        panels = re.findall(r'data-share="([^"]*)"\s+data-rankings="([^"]+)"', hero)
        for (dialog_id, path), badge in zip(panels, featured, strict=True):
            assert path == route._href(badge.board)
            assert dialog_id == (route._share_id(badge) if badge.kind == "rank" else "")
        if top.kind != "rank":
            assert "data-open" not in hero and "pixel-cup" not in hero


async def test_tied_first_says_what_tied_means():
    html = (await _get("/benchmark/vendors/aiark")).text
    assert "Tied with Apollo.io" in html and "Tied 1st" in html
    apollo = (await _get("/benchmark/vendors/apollo")).text
    assert 'class="plaque tied"' in apollo and "Tied with AI Ark" in apollo
    assert "1</b> shared lead" in apollo
    assert "of 4 vendors" in (await _get("/benchmark/vendors/sixtyfour")).text
    assert "margin of error" not in html and "too close to call" not in html


async def test_vendor_results_one_table_best_per_test_or_all():
    html = (await _get("/benchmark/vendors/sixtyfour")).text
    res = bp.vendor_results("sixtyfour")
    table = html.split('<div class="tests" data-rows>')[1].split('<p class="mono legend">')[0]
    assert table.count('class="tr"') == len({b.slug for b, _ in res})
    assert table.count('class="tr"') + table.count('class="tr x"') == len(res)
    assert "people.intelligence.start" in table
    assert '<details class="all">' not in html
    seg = html.split('class="seg small rows"')[1].split("</div>")[0]
    assert 'data-rows="best" aria-pressed="true">Best per test<' in seg
    assert f'data-rows="all" aria-pressed="false">All results ({len(res)})<' in seg
    assert "<h2>Results by test</h2>" in html


async def test_place_never_exceeds_the_field():
    for v in bp.vendors():
        html = (await _get(f"/benchmark/vendors/{v}")).text
        for pos, n in re.findall(r"(\d+)(?:st|nd|rd|th) of (\d+)", html):
            assert int(pos) <= int(n), (v, pos, n)


async def test_share_panel_names_both_badges_and_keeps_the_strip_url():
    html = (await _get("/benchmark/vendors/anymailfinder")).text
    panel = _dialog(html)
    for style, name in (("card", "Plaque"), ("strip", "Ticket")):
        button = panel.split(f'data-style="{style}">')[1].split("</button>")[0]
        assert 'aria-hidden="true"' in button and button.endswith(f"</svg>{name}")
    assert "work-email.svg?style=strip" in panel.split('data-strip="')[1].split('"')[0]


async def test_share_panel_has_no_grid_switch():
    html = (await _get("/benchmark/vendors/anymailfinder")).text
    panel = _dialog(html)
    assert "data-grid" not in panel
    assert 'width="350" height="154"' in panel and 'width="222" height="254"' in panel
    assert "width=&quot;350&quot;" in panel and "width=&quot;222&quot;" in panel
    assert "height=&quot;34&quot;" not in panel


async def test_home_podiums_say_places_in_words():
    html = (await _get("/benchmark")).text
    pods = re.findall(r'<div class="podium">(.*?)</div>', html, re.S)
    assert pods and not any(re.search(r'class="blk[^"]*">=', p) for p in pods)
    assert "Ties are marked =" not in html and "the same top score" in html
    phone = next(p for p in pods if "surfe" in p)
    assert 'class="bridge' not in html and "margin of error" not in html
    assert phone.count('src="/media/benchmark/podium-cup.svg"') == 1 and ">2nd<" in phone
    work = next(p for p in pods if "anymailfinder" in p)
    assert work.count('src="/media/benchmark/podium-cup.svg"') == 1 and ">2nd<" in work and ">3rd<" in work


def test_a_podium_bridges_the_steps_that_share_first(monkeypatch):
    tie = bp.board("people-search", "job-title-no-company")
    monkeypatch.setattr(bp, "board", lambda slug, input_slug=None: tie)
    pod = route._podium("people-search")
    assert pod.count('class="step t ') == 2 and ">3rd<" in pod
    bridge = pod.split('class="bridge')[1]
    assert "Tied for 1st place" in bridge and 'class="pixel-cup muted"' in bridge
    assert pod.count('src="/media/benchmark/podium-cup.svg"') == 1


async def test_home_cards_name_the_vendor_count_without_a_see_all_link():
    html = (await _get("/benchmark")).text
    assert "See all" not in html and 'class="more' not in html
    assert "200 questions · 28 vendors" in html


async def test_legends_use_the_same_pixel_trophies_as_the_podium():
    for path, marker in (("/benchmark", 'class="explain"'), ("/benchmark/vendors/sixtyfour", 'class="mono legend"')):
        html = (await _get(path)).text
        assert "\U0001F3C6" not in html and "\U0001F3C5" not in html
        assert "/media/benchmark/trophy" not in html
        legend = html.split(marker)[1].split("</span></")[0]
        assert legend.count('src="/media/benchmark/podium-cup.svg"') == 2
        assert 'class="pixel-cup"' in legend and 'class="pixel-cup muted"' in legend


async def test_vendor_results_use_gold_for_first_and_muted_gold_for_ties_only():
    for vendor in ("sixtyfour", "aiark"):
        html = (await _get(f"/benchmark/vendors/{vendor}")).text
        table = html.split('class="tests" data-rows>')[1].split('<p class="mono legend">')[0]
        places = re.findall(r'<span class="pl(?: g)?">(.*?)</span>', table)
        assert any(p.endswith("Tied 1st" if vendor == "aiark" else ">1st") for p in places)
        for place in places:
            if place.endswith("1st"):
                assert 'src="/media/benchmark/podium-cup.svg"' in place
                assert ('class="pixel-cup muted"' in place) == place.endswith("Tied 1st")
            else:
                assert "<img" not in place


async def test_vendor_table_says_it_shows_the_best_result():
    html = (await _get("/benchmark/vendors/aiark")).text
    assert "<h2>Results by test</h2>" in html and "Best per test" in html


async def test_platform_rows_show_each_platform_logo():
    html = (await _get("/benchmark/company-enrich")).text
    plat = html.split('<section class="plat">')[1].split("</section>")[0]
    for src in ("/media/home-v2/v/clay.png", "/media/home-v2/b/composio.png", "/media/home-v2/b/deepline.png",
                "/logos/firecrawl.svg", "/media/treg-router/fullenrich.svg", "/logos/apollo.svg", "/logos/exa.svg"):
        assert f'src="{src}"' in plat


async def test_segments_are_hidden_for_now():
    assert bp.segments("company-enrich", bp.boards("company-enrich")[0].input_slug) == []
    r = await _get("/benchmark/company-enrich")
    assert "Segment:" not in r.text and "?segment=" not in r.text
    r = await _get("/benchmark/company-enrich?segment=australia")
    assert r.status_code == 302 and r.headers["location"] == "/benchmark/company-enrich"
    r = await _get("/benchmark/people-search?input=job-title-no-company&segment=united-states")
    assert r.status_code == 302 and r.headers["location"] == "/benchmark/people-search?input=job-title-no-company"


async def test_hidden_segments_only_redirect_to_published_board_inputs():
    for path in ("/benchmark/unknown", "/benchmark/work-email?input=unknown",
                 "/benchmark/work-email?input=structured-filters", "/benchmark/work-email?input=https%3A%2F%2Fexample.org"):
        r = await _get(path + ("&" if "?" in path else "?") + "segment=australia")
        assert r.status_code == 404 and "location" not in r.headers
    for slug in bp.BOARDS:
        for board in bp.boards(slug):
            path = f"/benchmark/{slug}?input={board.input_slug}"
            r = await _get(path + "&segment=australia")
            assert r.status_code == 302 and r.headers["location"] == path


async def test_platform_table_shows_both_router_rows():
    html = (await _get("/benchmark/company-enrich")).text
    plat = html.split('<section class="plat">')[1].split("</section>")[0]
    assert plat.count('class="row me"') == 1 and plat.count('class="row me pro"') == 1
    assert plat.index('class="row me pro"') < plat.index("treg Router Pro")
    assert plat.index("treg Router Pro") < plat.index("Composio") < plat.index("treg Router Flash")
    assert "Best route found on these questions: CompanyEnrich" in plat
    other = (await _get("/benchmark/company-search")).text.split('<section class="plat">')[1]
    assert "treg, default route" in other and "Router" not in other.split("</section>")[0]


async def test_platform_table_has_no_time_column():
    plat = (await _get("/benchmark/work-email")).text.split('<section class="plat">')[1].split("</section>")[0]
    assert "<span>Time</span>" not in plat and 'class="t num"' not in plat


async def test_vendor_search_has_a_hidden_empty_state():
    html = (await _get("/benchmark/work-email")).text
    assert '<p class="none" data-none hidden>No vendor matches <q data-q></q>.</p>' in html


async def test_board_tools_csv_by_the_search_and_no_copy_link():
    html = (await _get("/benchmark/work-email")).text
    assert "data-copy-link" not in html
    tools = html.split('<div class="tools">')[1].split("</div>")[0]
    assert 'data-find' in tools and 'data-csv="work-email"' in tools and "<svg" in tools
    head = html.split('<div class="acts">')[1].split("</div>")[0]
    assert 'href="#method"' in head and "<svg" in head and "data-csv" not in head


async def test_benchmark_csv_uses_current_tool_ids_for_published_results():
    catalog = catalog_store.load()
    jobs = {job["cap"]: job for job in bp.data()["jobs"]}
    for slug, cap in bp.BOARDS.items():
        for board in jobs[cap]["boards"]:
            if board.get("segment"):
                continue
            html = (await _get(route._board_href(slug, bp.slugify(board["label"])))).text
            rows = json.loads(html.split('id="csv-data">')[1].split("</script>")[0])
            assert [row["endpoint"] for row in rows] == [catalog.id_of(r["e"]) for r in board["rows"]]


async def test_benchmark_footer_matches_home_v2_with_its_own_attribution():
    home = (await _get("/?home=v2")).text
    footer = re.search(r'<footer class="site-foot">.*?</footer>', home, re.S).group()
    assert "landing-footer" in footer and "{FOOTER_REF}" not in footer
    css = '/media/home-v2/site-footer.css'
    assert css in home and (await _get(css)).status_code == 200
    for path in ("/benchmark", "/benchmark/work-email", "/benchmark/vendors/anymailfinder"):
        page = (await _get(path)).text
        assert css in page
        assert footer.replace("landing-footer", "benchmark-footer") in page


async def test_overview_finder_includes_vendors_outside_the_podiums():
    html = (await _get("/benchmark")).text
    finder = html.split('id="vendors"')[1].split("</nav>")[0]
    assert sorted(re.findall(r'href="/benchmark/vendors/([^"]+)"', finder)) == sorted(bp.vendors())


async def test_comparison_uses_each_vendors_best_score_for_the_same_input():
    html = (await _get("/benchmark/work-email")).text
    data = json.loads(html.split('id="pair-data">')[1].split("</script>")[0])
    by_input = {b["href"]: b for b in data["boards"]}
    current = set()
    for slug in bp.BOARDS:
        for board in bp.boards(slug):
            result = by_input.pop(f"/benchmark/{slug}?input={board.input_slug}")
            assert result["test"] == board.name and result["input"] == board.input_label
            expected = {}
            for row in board.rows:
                expected[row.vendor] = max(expected.get(row.vendor, row.net), row.net)
            assert result["scores"] == {v: f"{net:.1f}" for v, net in expected.items()}
            current.update(expected)
    assert not by_input
    assert data["vendors"] == {v: bp.name(v) for v in current}


async def test_comparison_tray_keeps_the_page_context():
    for ext in ("js", "css"):
        assert (await _get(f"/media/benchmark/compare.{ext}")).status_code == 200
    for slug in bp.BOARDS:
        for board in bp.boards(slug):
            path = f"/benchmark/{slug}?input={board.input_slug}"
            html = (await _get(path)).text
            assert html.count('id="pair"') == 1
            assert 'href="/benchmark/compare">Full comparison' in html
            assert f'data-board="{path}"' in html
            assert '/media/benchmark/compare.js' in html and '/media/benchmark/compare.css' in html


async def test_tray_result_links_are_limited_to_published_inputs():
    html = (await _get("/benchmark/work-email")).text
    template = ET.fromstring(re.search(r'<template id="pair-links">.*?</template>', html, re.S)[0])
    expected = {f"/benchmark/{slug}?input={b.input_slug}" for slug in bp.BOARDS for b in bp.boards(slug)}
    assert {link.attrib["href"] for link in template.findall("a")} == expected


async def test_overview_and_vendor_pages_link_straight_to_comparison():
    for path, target in [("/benchmark", bc.PATH), ("/benchmark/vendors/anymailfinder", bc.PATH + "?left=anymailfinder"),
                         ("/benchmark/vendors/sixtyfour", bc.PATH + "?left=sixtyfour")]:
        html = (await _get(path)).text
        assert f'<a class="btn pair-trigger" href="{target}">' in html
        assert 'id="pair"' not in html and 'id="pair-data"' not in html
        assert '/media/benchmark/compare.js' not in html


async def test_comparison_with_one_vendor_has_an_empty_key_and_only_compatible_choices():
    for metric in bc.METRICS:
        page = (await _get(f"{bc.PATH}?left=anymailfinder&metric={metric}")).text
        assert 'data-left="anymailfinder" data-right=""' in page
        assert '/media/og/benchmark/vendors/anymailfinder.jpg' in page
        assert 'id="pair"' not in page and 'class="match-key ' not in page
        assert 'class="duels"' not in page and 'class="coverage"' not in page
        assert page.split("<template>")[0].count('class="face">–') == 2
        assert 'class="keycap empty-cap"' in page and 'aria-label="Add vendor"' in page
        choices = page.split('id="choices-1"')[1].split('</div>')[0]
        assert set(re.findall(r'data-id="([^"]+)"', choices)) == set(dict(bc.opponents("anymailfinder")))
        assert f'left=anymailfinder&amp;right=sixtyfour&amp;metric={metric}' in choices
        assert 'right=anymailfinder' not in page and 'right=&amp;' not in page


async def test_each_board_input_and_vendor_has_a_dedicated_image():
    images = set()
    for slug in bp.BOARDS:
        for board in bp.boards(slug):
            html = (await _get(route._board_href(slug, board.input_slug))).text
            image = re.search(r'property="og:image" content="([^"]+)"', html)[1]
            assert image not in images and "/media/og/benchmark/" in image
            assert (await _get(image)).status_code == 200
            images.add(image)
    for vendor in bp.vendors():
        assert (await _get(f"/media/og/benchmark/vendors/{vendor}.jpg")).status_code == 200


async def test_compare_overview_shares_a_neutral_card_without_changing_the_default_scoreboard():
    base = get_settings().public_url.rstrip("/")
    left, right = bc.default_pair()
    overview = (await _get(bc.PATH)).text
    pair = (await _get(bc.href(left, right, "quality"))).text
    image = f"{base}/media/og/benchmark/compare.jpg"
    assert f'property="og:url" content="{base}{bc.PATH}"' in overview
    assert f'property="og:image" content="{image}"' in overview
    assert f'name="twitter:image" content="{image}"' in overview
    assert 'property="og:title" content="Compare data APIs head to head | treg benchmark"' in overview
    assert f'property="og:image" content="{base}{bc.PATH}/share.jpg?left={left}&amp;right={right}' in pair
    assert overview.split("<body", 1)[1] == pair.split("<body", 1)[1]
    with Image.open(io.BytesIO((await _get(image)).content)) as jpg:
        assert jpg.format == "JPEG" and jpg.size == (1200, 630)


async def test_compare_renders_and_shares_the_requested_pair_and_metric():
    images = set()
    for metric in bc.METRICS:
        path = bc.href("sixtyfour", "apollo", metric)
        result = bc.score("sixtyfour", "apollo", metric)
        page = (await _get(path)).text
        assert 'id="pair"' not in page
        assert f'class="score-face" data-metric="{metric}"' in page.split("<template>")[0]
        assert result.verdict in page.split("<template>")[0]
        assert path.replace("&", "&amp;") in re.search(r'property="og:url" content="([^"]+)"', page)[1]
        image = re.search(r'property="og:image" content="([^"]+)"', page)[1].replace("&amp;", "&")
        assert f"left=sixtyfour&right=apollo&metric={metric}" in image
        response = await _get(image)
        assert response.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(response.content)) as jpg:
            assert jpg.size == (1200, 630)
        images.add(response.content)
    assert len(images) == len(bc.METRICS)


async def test_each_square_targets_a_shared_input_with_the_same_winners_and_answer_grids():
    pair = ("datalegion", "blitzapi")
    for metric in bc.METRICS:
        score = bc.score(*pair, metric)
        page = (await _get(bc.href(*pair, metric))).text
        assert f'id="head-to-head" class="leaders head-to-head" data-metric="{metric}"' in page
        targets = re.findall(r'aria-controls="(result-[^"]+)"', page.split("<template>")[0])
        assert targets == re.findall(r'<details class="duel" id="([^"]+)">', page)
        for target, match in zip(targets, score.matches, strict=True):
            detail = page.split(f'id="{target}">')[1].split("</details>")[0]
            assert route._board_href(match.board.slug, match.board.input_slug) in detail
            stats = detail.split(f'class="duel-values" data-measure="{metric}"')[1].split('class="duel-gap"')[0]
            winners = re.findall(r'class="duel-value( better)?"', stats)
            assert winners == [" better" if match.winner == i else "" for i in range(2)]
            grids = re.findall(r'<div class="matrix".*?</div>', detail)
            for grid, row in zip(grids, match.rows, strict=True):
                assert grid == route._cells(row.right, row.wrong, "matrix")
        extra = page.split('class="coverage"')[1]
        expected = {route._board_href(b.slug, b.input_slug) for b, rows in bc.boards()
                    if (pair[0] in rows) != (pair[1] in rows)}
        assert set(re.findall(r'href="(/benchmark/[^"]+\?input=[^"]+)"', extra)) == expected


def test_gaps_use_the_correct_units_and_distinguish_missing_data_from_a_tie():
    for left, right, metric, label in [
        ("datalegion", "blitzapi", "quality", "8.7 pts"),
        ("datalegion", "blitzapi", "cost", "$0.1118"),
        ("datalegion", "blitzapi", "speed", "0.1 s"),
        ("datalegion", "blitzapi", "speed", "Unscored"),
        ("aiark", "leadsforge", "cost", "Unscored"),
        ("airscale", "wiza", "quality", "Tie"),
    ]:
        score = bc.score(left, right, metric)
        assert any(f'class="duel-gap">{label}</span>' in route._duel_values(score, m) for m in score.matches)


async def test_compare_rejects_invalid_pairs_and_metrics():
    assert (await _get("/benchmark/compare/share.jpg?left=apollo")).status_code == 404
    for path in ("/benchmark/compare", "/benchmark/compare/share.jpg"):
        for query in ("left=unknown&right=apollo", "left=apollo&right=apollo", "metric=invalid",
                      "left=anymailfinder&right=companyenrich", "left=unknown", "right=apollo", "left=apollo&metric=x"):
            assert (await _get(f"{path}?{query}")).status_code == 404


def test_comparison_scores_use_only_matching_inputs_and_price_and_time_measurements():
    _, artwork = bc._artwork()
    for left in bc.vendors():
        assert "vendor-" + left in artwork
        for right, tests in bc.opponents(left):
            if left > right:
                continue
            shared = [(b, rows[left], rows[right]) for b, rows in bc.boards() if left in rows and right in rows]
            assert tests == len({b.slug for b, _, _ in shared})
            for metric, value in (("quality", lambda r: round(r.net, 1)),
                                  ("cost", lambda r: -r.cost if r.cost else None),
                                  ("speed", lambda r: -r.latency if r.latency is not None else None)):
                result = bc.score(left, right, metric)
                assert [m.board for m in result.matches] == [b for b, _, _ in shared]
                valid = [(value(a), value(b)) for _, a, b in shared if None not in (value(a), value(b))]
                assert result.total == len(valid)
                assert result.wins == (sum(a > b for a, b in valid), sum(a < b for a, b in valid))
                if result.wins[0] == result.wins[1]:
                    assert result.leader is None


async def test_test_menu_links_all_boards_and_marks_only_current_test():
    for slug in bp.BOARDS:
        html = (await _get(f"/benchmark/{slug}")).text
        menu = html.split('<details class="jump">')[1].split("</details>")[0]
        assert re.findall(r'href="/benchmark/([^"]+)"', menu) == list(bp.BOARDS)
        assert re.findall(r'href="/benchmark/([^"]+)" aria-current=page', menu) == [slug]
