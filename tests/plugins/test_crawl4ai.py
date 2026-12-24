"""Crawl4AI's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, crawl4ai

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"data": {"text_len": 80, "markdown": _PAGE}}, False),
    ({"data": {"text_len": 80, "html": "<p>Example</p>"}}, False),
    ({"data": {"markdown": _PAGE}}, False),
    ({"data": {"text_len": None, "markdown": _PAGE}}, False),
    ({"data": {"text_len": 0, "markdown": _PAGE}}, True),
    ({"data": {"text_len": 52, "markdown": _WALL}}, True),
    ({"data": {"markdown": ""}}, True),
    ({"data": {}}, True),
    ({"data": None}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_the_length_the_markdown_and_a_wall(body, missed):
    assert crawl4ai.no_page(None, _answer(body)) is missed
