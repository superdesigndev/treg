"""Firecrawl's outcome and billing plugins."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, firecrawl

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


def _scrape(markdown: str | None, status: object = 200) -> dict:
    return {"success": True, "data": {"markdown": markdown, "metadata": {"statusCode": status}}}


@pytest.mark.parametrize("body,missed,pages", [
    (_scrape(_PAGE), False, 1),
    ({"data": {"links": ["https://example.com/a"]}}, False, 1),
    (_scrape(_PAGE, 404), True, 1),
    (_scrape("", "503"), True, 1),
    (_scrape(_WALL), True, 0),
    (_scrape(""), True, 0),
    ({"data": None}, True, 0),
    ({}, True, 0),
    (None, True, 0),
])
def test_a_page_the_target_refused_is_a_miss_that_is_billed(body, missed, pages):
    assert firecrawl.no_page(None, _answer(body)) is missed
    assert firecrawl.pages_billed(None, _answer(body)) == pages
