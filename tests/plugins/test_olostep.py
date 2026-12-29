"""Olostep's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, olostep

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"result": {"markdown_content": _PAGE}}, False),
    ({"result": {"markdown_content": _WALL}}, True),
    ({"result": {"markdown_content": ""}}, True),
    ({"result": None}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_the_markdown_and_a_wall(body, missed):
    assert olostep.no_page(None, _answer(body)) is missed
