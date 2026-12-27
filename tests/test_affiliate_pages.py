from decimal import Decimal
import html
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from fastapi.testclient import TestClient
from PIL import Image

from treg.api import app
from treg.config import get_settings
from treg.domain.catalog import store
from treg.routers.signup_cookies import AFFILIATE_COOKIE_MAX_AGE

WEB = Path(__file__).resolve().parents[1] / "src/treg/web"


def test_affiliate_documents_and_assets():
    client = TestClient(app)
    endpoints, providers = store.headline_counts(store.load())
    for path, name, mime in (("/affiliates", "affiliates.html", "text/html"),
                             ("/affiliates.md", "affiliates.md", "text/markdown")):
        response = client.get(path, follow_redirects=False)
        head = client.head(path, follow_redirects=False)
        assert response.status_code == head.status_code == 200
        assert head.headers["content-type"] == response.headers["content-type"] == mime + "; charset=utf-8"
        assert not head.content
        template = (WEB / name).read_text()
        expected = template.replace("{ENDPOINTS}", endpoints).replace("{PROVIDERS}", providers)
        assert response.text == re.sub(r"<!--/?hosted-->\n?", "", expected)
        assert "6 months after first payment" in response.text
        assert client.get(path + "/").text == response.text

    for path in ("/affiliates", "/sitemap-pages.xml"):
        legacy = client.get(path + "?ref=kit", headers={"Host": "treg.superdesign.dev"}, follow_redirects=False)
        assert legacy.status_code == 301
        assert legacy.headers["location"] == f"https://treg.to{path}?ref=kit"
    page = client.get("/affiliates").text
    graph = json.loads(page.split('<script type="application/ld+json">')[1].split("</script>")[0])
    assert "FAQPage" in {item["@type"] for item in graph["@graph"]}
    assert page.count('src="/sitetrack.js"') == page.count('src="/click-id.js"') == 1
    media = "/media/affiliates/"
    css = client.get(media + "style.css").text
    js = client.get(media + "app.js").text
    assert "./" not in page + css + js
    paths = set(re.findall(r'(?:src|href)="(/media/affiliates/[^"]+)"', page))
    paths.update(re.findall(r"url\((/media/affiliates/[^)]+)\)", css))
    assert {media + "app.js", media + "style.css", media + "assets/treg.svg"} <= paths
    for path in paths:
        asset = client.get(path)
        assert asset.status_code == 200 and asset.content == (WEB / path[1:]).read_bytes(), path
    card = "/media/og/affiliates.jpg"
    for tag in ("og:image", "twitter:image"):
        assert f'"{tag}" content="https://treg.to{card}"' in page
    image = client.get(card)
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    with Image.open(BytesIO(image.content)) as decoded:
        decoded.load()
        assert decoded.size == (1200, 630)


async def test_affiliate_discovery_and_attribution(clients, monkeypatch):
    for sitemap in ("/sitemap.xml", "/sitemap-pages.xml"):
        response = await clients.get(sitemap)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/xml; charset=utf-8"
        urls = ElementTree.fromstring(response.text).findall(".//{*}loc")
        assert [u.text for u in urls].count("https://treg.to/affiliates") == 1
    index = (await clients.get("/llms.txt")).text
    section = index.split("## Affiliate Program\n")[1].split("\n## ")[0]
    for url in ("https://treg.to/affiliates", "https://treg.to/affiliates.md", "https://partners.dub.co/treg"):
        assert f"({url})" in section
    assert ("Given an affiliate partner's code, the binary CLI takes `--ref <code>` on `treg login` (or\n"
            "  `sh -s -- --ref <code>` on the installer) so the new team is credited to that partner; "
            "the Python CLI has no `--ref`.") in index
    terms = (await clients.get("/terms")).text.split('id="affiliate-program"')[1].split("</ul>")[0]
    assert AFFILIATE_COOKIE_MAX_AGE == 90 * 24 * 3600
    assert "90-day last-click cookie" in terms
    assert "The last affiliate link opened wins." in terms
    for path in ("/", "/?home=v2", "/pricing", "/compare", "/terms", "/showcase", "/smart-router",
                 "/use-cases/seo-data-for-ai-agents", "/affiliates"):
        footer = (await clients.get(path)).text.split("<footer")[1].split("</footer>")[0]
        assert footer.count('<a href="/affiliates">Affiliates</a>') == 1, path
    monkeypatch.setattr(get_settings(), "public_url", "https://registry.example.internal")
    for path in ("/affiliates", "/affiliates.md", "/sitemap-pages.xml"):
        assert (await clients.get(path)).status_code == 404
    for path in ("/", "/terms", "/pricing", "/llms.txt", "/sitemap.xml"):
        assert "/affiliates" not in (await clients.get(path)).text


async def test_affiliate_sections_and_faq(clients):
    page = (await clients.get("/affiliates")).text
    main = page.split('<main id="main">')[1].split("</main>")[0]
    sections = re.findall(r'<(?:header|section)\b[^>]*\b(?:id="([^"]+)"|class="(hero|strip)")', main)
    assert [anchor or kind for anchor, kind in sections] == [
        "hero", "strip", "calculator", "why", "bounty", "compare", "kit", "terms", "faq", "start",
    ]
    faq = main.split('id="faq"')[1].split('id="start"')[0]
    questions = re.findall(r"<details\b([^>]*)>\s*<summary\b", faq)
    assert len(questions) == 14
    assert sum("open" in attrs.split() for attrs in questions) == 3


async def test_affiliate_calculator_starts_on_dev_newsletter(clients):
    page = (await clients.get("/affiliates")).text
    selected = re.findall(r'<button[^>]*data-v="([^"]+)"[^>]*aria-pressed="true">([^<]+)', page)
    assert selected == [("2000,3,50", "Dev Newsletter")]
    sliders = dict(re.findall(r'<input[^>]*id="r-(\w+)"[^>]*value="([^"]+)"', page))
    assert [sliders[key] for key in ("clicks", "conv", "top")] == selected[0][0].split(",")
    assert 'data-m="single" aria-pressed="true"' in page
    assert 'id="t-total">$3,600</strong>' in page


async def test_affiliate_link_placements(clients):
    page = (await clients.get("/affiliates")).text
    placements = []
    dub = set()
    apply = set()
    for href, label in re.findall(r'<a\b[^>]*\bhref="([^"]+)"[^>]*>([^<]*)', page):
        url = urlsplit(html.unescape(href))
        query = parse_qs(url.query, keep_blank_values=True)
        if url.hostname in (None, "treg.to", "go.treg.to"):
            assert not any(key.startswith("utm_") for key in query)
        else:
            placement, = query["utm_content"]
            placements.append(placement)
            if (url.scheme, url.hostname, url.path) == ("https", "partners.dub.co", "/treg"):
                dub.add(placement)
                if label.strip() == "Apply":
                    apply.add(placement)
    assert len(set(placements)) == len(placements) == 23 and all(placements)
    assert apply == {"nav_apply", "hero_apply", "calc_apply", "bounty_card_apply", "compare_apply",
                     "kit_slug_apply", "faq_bottom_apply", "closing_apply"}
    assert dub == apply | {"bounty_terms", "workbench_bounty", "kit_apply", "summary_apply",
                           "terms_payouts", "faq_dashboard", "faq_apply"}


async def test_smart_router_example_receipt(clients):
    catalog = store.load()
    page = (await clients.get("/smart-router")).text
    receipt = page.split('id="receipt-roll">')[1].split("</ul>")[0]
    rows = re.findall(r'<li><span>([^<]+)</span>.*?<data value="([^"]+)">\$([^<]+)</data>', receipt)
    tools = ("apollo.people.enrich", "hunter.people.email.find", "firecrawl.web.scrape", "moz.web.backlinks.list")
    total = Decimal(0)
    for tool, (label, value, shown) in zip(tools, rows[:4], strict=True):
        entry = catalog.by_id[tool]
        price = catalog.cost_view(entry["cost"], entry["provider"])
        assert label == entry["capability"]
        assert value == shown
        assert Decimal(value) == round(Decimal(str(price["usd"])), 4)
        total += Decimal(value)
    assert total == Decimal("0.0582")
    assert f'id="receipt-total">${total}</b>' in page
