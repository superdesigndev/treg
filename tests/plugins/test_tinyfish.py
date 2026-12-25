"""TinyFish's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, tinyfish

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"results": [{"url": "https://example.com/a", "final_url": "https://example.com/a", "text": _PAGE}], "errors": []}, False),
    ({"results": [{"text": ""}, {"text": _PAGE}]}, False),
    ({"results": [{"url": "https://example.com/a", "final_url": "https://example.com/", "text": _PAGE}]}, True),
    ({"results": [{"text": _WALL}]}, True),
    ({"results": [{"text": ""}]}, True),
    ({"results": []}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_every_fetched_page(body, missed):
    assert tinyfish.no_page(None, _answer(body)) is missed
