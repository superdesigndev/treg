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


@pytest.mark.parametrize("body,creators", [
    ({"accounts": [{"user_id": 1}, {"user_id": 2}]}, 2),
    ({"accounts": [{"user_id": 1}, None]}, 1),
    ({"accounts": []}, 0),
    ({"accounts": "N/A"}, 0),
    ({"accounts": {"user_id": 1}}, 0),
    ({"detail": "quota"}, 0),
    (None, 0),
])
def test_creators_returned_counts_only_listed_creators(body, creators):
    answer = Answer(status=200, headers={}, raw=b"", body=body)
    assert influencersclub.creators_returned(None, answer) == creators
