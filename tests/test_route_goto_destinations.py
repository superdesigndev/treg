"""Routed Google search names the site behind a google.com/goto link when the breadcrumb shows it."""

from __future__ import annotations

import pytest

from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog.routing import paths

from test_routing import _relay_by_provider

GOTO = "https://www.google.com/goto?url=CAESexampletoken"


def _row(breadcrumb, url=GOTO, **extra):
    return {"type": "organic", "domain": "google.com", "url": url, "breadcrumb": breadcrumb, **extra}


def _answer(rows):
    return {"status_code": 20000, "cost": 0.002, "tasks": [
        {"status_code": 20000, "result": [{"items": rows, "items_count": len(rows)}]}]}


@pytest.fixture
def dataforseo(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_DATAFORSEO", "login:password")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "dataforseo")
    get_settings.cache_clear()

    def answers(rows):
        monkeypatch.setattr(call_service, "relay", _relay_by_provider({"dataforseo": [(200, _answer(rows))]}, []))
    yield answers
    get_settings.cache_clear()


async def test_a_goto_row_is_named_by_its_breadcrumb_and_stays_as_sent(clients, dataforseo):
    rows = [_row("https://www.example.org › services › plumbing"),
            _row("140+ comments · 3 years ago"),
            _row("https://shop.example.com › … › taps", url="https://shop.example.com/taps"),
            _row("https://blog.example.net")]
    dataforseo(rows)
    r = await clients.post("/call/treg.google.serp.organic", json={"q": "plumber"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["_treg"]["destinations"] == [{"index": 0, "host": "example.org"}, {"index": 3, "host": "blog.example.net"}]
    assert d["output"]["results"] == rows and d["raw"]["tasks"] == _answer(rows)["tasks"]


async def test_the_index_counts_the_rows_left_by_strict_filters(clients, dataforseo):
    dataforseo([_row("https://other.example › a"), _row("https://en.example.org › wiki")])
    r = await clients.post("/call/treg.google.serp.organic", json={"q": "site:example.org coffee"},
                           headers={"X-Treg-Route-Strict-Filters": "1"})
    d = r.json()
    assert len(d["output"]["results"]) == 1, r.text
    assert d["_treg"]["destinations"] == [{"index": 0, "host": "en.example.org"}]


async def test_nothing_to_say_is_no_member_and_a_direct_call_never_has_one(clients, dataforseo):
    dataforseo([_row("https://example.org › a", url="https://example.org/a"), _row(None)])
    r = await clients.post("/call/treg.google.serp.organic", json={"q": "plumber"})
    assert r.status_code == 200 and "destinations" not in r.json()["_treg"], r.text

    rows = [_row("https://example.org › a")]
    dataforseo(rows)
    r = await clients.post("/call/dataforseo.google.serp.organic", json=[{"keyword": "plumber"}])
    assert r.status_code == 200 and r.json() == {"status_code": 20000, "tasks": _answer(rows)["tasks"]}, r.text


@pytest.mark.parametrize("breadcrumb", [
    None, "", 7, ["https://example.org"], "example.org › wiki", "2.4M+ followers", "https://", "https:// › wiki",
    "https://[bad", "https://exam… › wiki", "https://example.org... › wiki", "https://localhost › wiki",
    "https://*.example.org", "https://example.org>wiki", "https://example.org,wiki",
    "https://user@example.org › wiki", "https://example.org\\@other.example", "https://example.org\\wiki",
    "https://192.0.2.7 › wiki", "https://1.2 › wiki", "https://example.c › wiki", "https://example.c0m › wiki"])
def test_an_unclear_breadcrumb_names_no_host(breadcrumb):
    assert paths.goto_destinations([_row(breadcrumb)]) == []


@pytest.mark.parametrize("rows", [None, {}, "x", [None, 3, "https://google.com/goto", []], [{}], [{"url": "http://[bad"}]])
def test_odd_answers_are_read_without_failing(rows):
    assert paths.goto_destinations(rows) == []


@pytest.mark.parametrize("key", ["url", "link", "href"])
def test_any_link_field_and_an_international_host_are_read(key):
    row = {key: "https://google.com/goto/token", "breadcrumb": "HTTPS://WWW.Bücher.example:443/a › b"}
    assert paths.goto_destinations([row]) == [{"index": 0, "host": "bücher.example"}]


@pytest.mark.parametrize("host", ["xn--e1afmkfd.xn--p1ai", "пример.рф", "a-b.example.co.uk"])
def test_a_host_on_any_real_ending_is_named(host):
    assert paths.goto_destinations([_row(f"https://{host} › a")]) == [{"index": 0, "host": host}]


@pytest.mark.parametrize("host", ["medium.com", "youtube.com", "tiktok.com"])
def test_an_at_sign_in_the_path_keeps_the_host(host):
    assert paths.goto_destinations([_row(f"https://www.{host}/@name › a")]) == [{"index": 0, "host": host}]
