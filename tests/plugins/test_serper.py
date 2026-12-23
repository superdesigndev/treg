"""Serper's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, serper

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."
_REFUSED = "ERROR\n\nThe request could not be satisfied."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"text": _PAGE, "credits": 2}, False),
    ({"text": _WALL, "credits": 2}, True),
    ({"text": _REFUSED, "credits": 2}, True),
    ({"text": "", "markdown": _PAGE}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_the_text_a_wall_and_an_error_document(body, missed):
    assert serper.no_page(None, _answer(body)) is missed
