"""Search1API's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, search1api

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."
_REFUSED = "ERROR\n\nThe request could not be satisfied."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"results": {"content": _PAGE}}, False),
    ({"results": {"content": _WALL}}, True),
    ({"results": {"content": _REFUSED}}, True),
    ({"results": {"content": ""}}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_the_content_a_wall_and_an_error_document(body, missed):
    assert search1api.no_page(None, _answer(body)) is missed
