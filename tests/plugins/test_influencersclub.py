"""influencers.club's outcome plugin."""

from __future__ import annotations

import pytest

from treg.domain.plugins import Answer, influencersclub


@pytest.mark.parametrize("body,missed", [
    ({"result": {"instagram": {"username": "nasa"}}}, False),
    ({"result": {"email": "press@example.com", "linkedin": {"url": "https://example.com"}}}, False),
    ({"result": {"instagram": None, "youtube": {}, "tiktok": []}}, True),
    ({"result": {"email": "press@example.com"}}, True),
    ({"result": None}, True),
    ({"result": []}, True),
    ({"error": "creator_not_found"}, True),
    ([], True),
    (None, True),
])
def test_no_creator_needs_every_platform_empty(body, missed):
    answer = Answer(status=200, headers={}, raw=b"", body=body)
    assert influencersclub.no_creator(None, answer) is missed
