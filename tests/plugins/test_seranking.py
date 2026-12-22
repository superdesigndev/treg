"""SE Ranking's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, seranking



def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ([{"keyword": "a", "is_data_found": False}, {"keyword": "b", "is_data_found": True}], False),
    ([{"keyword": "a", "is_data_found": False}], True),
    ([], True),
    ({}, False),
    (None, False),
])
def test_no_keyword_data_needs_every_keyword_without_data(body, missed):
    assert seranking.no_keyword_data(None, _answer(body)) is missed
