"""Context.dev's outcome plugins."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, branddev

_WALL = "Just a moment... Enable JavaScript and cookies to continue. Performance and security by Cloudflare"
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents. " * 3


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


def _scrape(**formats: object) -> dict:
    empty = {"requested": False, "success": None, "data": None}
    return {"url": "https://example.com", **{name: empty for name in ("markdown", "html", "images", "screenshot")},
            **{name: {"requested": True, "success": data is not None, "data": data}
               for name, data in formats.items()},
            "key_metadata": {"credits_consumed": 1}}


@pytest.mark.parametrize("body,missed", [
    (_scrape(markdown=_PAGE), False),
    (_scrape(html="<html><body>Example</body></html>"), False),
    (_scrape(images=[{"src": "https://example.com/a.png"}]), False),
    (_scrape(screenshot="https://cdn.example.com/shot.png"), False),
    (_scrape(markdown=_WALL), True),
    (_scrape(html=f"<html><body>{_WALL}</body></html>"), True),
    (_scrape(markdown=""), True),
    (_scrape(markdown=None), True),
    (_scrape(images=[]), True),
    (_scrape(), True),
    ({"markdown": {"requested": True, "success": False, "data": None, "error_code": "NOT_FOUND"}}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_scrape_miss_reads_every_format_and_a_wall_in_the_markdown(body, missed):
    assert branddev.scrape_miss(None, _answer(body)) is missed


@pytest.mark.parametrize("body,missed", [
    (_scrape(markdown="  \n\t"), True),
    (_scrape(markdown=_WALL, images=[{"src": "image.png"}]), False),
    (_scrape(html=f"<script>{_WALL}</script><h1>Real page</h1>"), False),
    (_scrape(html="<p>  </p>"), True),
    (_scrape(html="<img src='/logo.png'>"), False),
    (_scrape(json={"price": 0}), False),
    (_scrape(parsed={"links": []}), False),
    (_scrape(bytes={"base64": "YQ=="}), False),
    (_scrape(product={"isProductPage": False}), False),
    (_scrape(highlights=["a passage"]), False),
    (_scrape(network=[]), True),
    (_scrape(changes={"changed": False}), False),
    ({"markdown": {"success": False, "data": "provider message"}}, True),
    ({"html": {"requested": False, "data": "stale"}}, True),
])
def test_scrape_miss_accepts_any_usable_requested_output(body, missed):
    assert branddev.scrape_miss(None, _answer(body)) is missed


@pytest.mark.parametrize("formats,credits", [
    ({"markdown": True, "html": True, "parse": True}, 1),
    ({"markdown": True, "json": False, "product": True}, 2),
    ({"json": True, "highlights": True, "product": True, "network": True}, 8),
])
def test_scrape_credit_bound_follows_requested_outputs(formats, credits):
    request = branddev.Request("POST", {}, {"formats": formats, "sharedParams": {"country": "us"}})
    assert branddev.scrape_request(request) is None
    assert branddev.scrape_credits(request) == credits


@pytest.mark.parametrize("options", [
    {"formats": {"markdown": False}}, {"formats": {"json": "true"}}, {"formats": {"other": True}},
    {"formats": {"changes": True}}, {"changesParams": {"streamId": "x"}},
    {"sharedParams": {"profile": "example"}}, {"sharedParams": {"actions": []}},
    {"sharedParams": {"parsers": {"pdf": {"ocr": "auto"}}}},
    {"sharedParams": {"parsers": {"pdf": []}}},
])
def test_scrape_requires_own_key_for_stateful_or_unbounded_options(options):
    request = branddev.Request("POST", {}, {"formats": {"markdown": True}, **options})
    assert branddev.scrape_request(request)["parameter"].startswith("body.")
