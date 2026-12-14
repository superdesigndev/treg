"""Hosted sitemap entries, manifest integrity, and hosted-only cross-links for /reviews/library/."""

from __future__ import annotations

import json
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings
from treg.routers.web import _reviews_library_manifest

SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
MANIFEST_PATH = Path(__file__).resolve().parents[1] / "src" / "treg" / "catalog" / "reviews_library_slugs.json"
EXPECTED_CATEGORIES = [
    "ai", "dev", "b2b", "fin", "shop", "food",
    "prod", "design", "social", "travel", "health", "media",
]


def _sitemap_entries(xml: str) -> dict[str, tuple[str, str]]:
    root = ET.fromstring(xml)
    entries: dict[str, tuple[str, str]] = {}
    for url in root.findall(f"{SITEMAP_NS}url"):
        loc = (url.findtext(f"{SITEMAP_NS}loc") or "").strip()
        lastmod = (url.findtext(f"{SITEMAP_NS}lastmod") or "").strip()
        priority = (url.findtext(f"{SITEMAP_NS}priority") or "").strip()
        entries[loc] = (lastmod, priority)
    return entries


def test_reviews_library_manifest_shape_and_size():
    assert MANIFEST_PATH.is_file()
    assert MANIFEST_PATH.stat().st_size < 50_000
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert raw == _reviews_library_manifest()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw["as_of"])
    assert raw["categories"] == EXPECTED_CATEGORIES
    assert len(raw["brands"]) == 1000
    assert len(set(raw["brands"])) == 1000
    assert all(re.fullmatch(r"[a-z0-9-]+", slug) for slug in raw["brands"])


async def test_hosted_sitemap_lists_reviews_library_and_excludes_aliases(clients: AsyncClient):
    manifest = _reviews_library_manifest()
    base = get_settings().public_url.rstrip("/")
    r = await clients.get("/sitemap.xml")
    assert r.status_code == 200
    entries = _sitemap_entries(r.text)

    hub = f"{base}/reviews/library/"
    assert entries[hub] == (manifest["as_of"], "0.8")

    for cat_id in manifest["categories"]:
        url = f"{base}/reviews/library/c/{cat_id}"
        assert url in entries, cat_id
        assert entries[url][0] == manifest["as_of"]

    for slug in manifest["brands"]:
        url = f"{base}/reviews/library/{slug}"
        assert url in entries, slug
        assert entries[url][0] == manifest["as_of"]

    for alias in ("/steal-their-customers", "/reviews-library"):
        assert alias not in r.text


async def test_self_hosted_sitemap_omits_reviews_library(monkeypatch):
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://registry.example.internal")
    get_settings.cache_clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            r = await c.get("/sitemap.xml")
            assert r.status_code == 200
            assert "/reviews/library" not in r.text
    finally:
        get_settings.cache_clear()


async def test_hosted_pages_link_to_reviews_library(clients: AsyncClient):
    reviews = await clients.get("/reviews")
    assert reviews.status_code == 200
    assert "hosted-->" not in reviews.text
    assert '<a href="/reviews/library/">See it run on 1,000 brands</a>' in reviews.text
    assert '<a href="/reviews/library/">Reviews Library</a>' in reviews.text

    resources = await clients.get("/resources")
    assert resources.status_code == 200
    assert "hosted-->" not in resources.text
    assert 'href="/reviews/library/"' in resources.text
    assert "Reviews Library" in resources.text

    for path in ("/", "/?home=v2", "/pricing"):
        r = await clients.get(path)
        assert r.status_code == 200, path
        assert '<a href="/reviews/library/">Reviews Library</a>' in r.text, path


async def test_self_hosted_pages_omit_reviews_library_links(monkeypatch):
    monkeypatch.setenv("TREG_PUBLIC_URL", "https://registry.example.internal")
    get_settings.cache_clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            for path in ("/reviews", "/resources", "/", "/?home=v2", "/pricing"):
                r = await c.get(path)
                assert r.status_code == 200, path
                assert "/reviews/library" not in r.text, path
    finally:
        get_settings.cache_clear()


async def test_fastapi_does_not_register_worker_owned_reviews_library_routes(clients: AsyncClient):
    for path in ("/reviews/library", "/reviews/library/", "/reviews/library/c/ai", "/reviews/library/chatgpt"):
        assert (await clients.get(path)).status_code == 404, path
    assert (await clients.get("/reviews")).status_code == 200
    # POST /reviews remains the authenticated review submission endpoint.
    assert (await clients.post("/reviews", json={"call_id": "missing", "usefulness": "useful"})).status_code == 404
