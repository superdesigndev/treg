"""Parallel's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, parallel

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"results": [{"full_content": _PAGE}], "errors": []}, False),
    ({"results": [{"full_content": None, "excerpts": ["An excerpt"]}]}, False),
    ({"results": [{"full_content": _WALL, "excerpts": ["An excerpt"]}]}, True),
    ({"results": [{"full_content": "", "excerpts": []}]}, True),
    ({"results": []}, True),
    ({"results": [{"full_content": ""}, {"full_content": _PAGE}], "usage": [{"count": 2}]}, False),
    ({"results": [{}, {}], "usage": []}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_one_page_and_counts_several(body, missed):
    assert parallel.no_page(None, _answer(body)) is missed
