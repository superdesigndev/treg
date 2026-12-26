"""Linkup's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, linkup

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"markdown": _PAGE}, False),
    ({"markdown": _WALL}, True),
    ({"markdown": ""}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_the_markdown(body, missed):
    assert linkup.no_page(None, _answer(body)) is missed
