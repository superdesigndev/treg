"""You.com's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, you

_WALL = "Verify you are human by completing the action below."
_PAGE = "# Example Domain\n\nThis domain is for use in illustrative examples in documents."


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ([{"markdown": _PAGE}], False),
    ([{"html": "<p>Example</p>"}], False),
    ([{"markdown": _WALL}], True),
    ([{"markdown": "", "html": ""}], True),
    ([{"markdown": ""}, {"markdown": _PAGE}], False),
    ([{"markdown": ""}, {"markdown": _WALL}], True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_page_reads_one_page_or_every_one(body, missed):
    assert you.no_page(None, _answer(body)) is missed
