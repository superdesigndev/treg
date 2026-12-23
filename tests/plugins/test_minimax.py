import pytest

from treg.domain.plugins import Request, minimax


@pytest.mark.parametrize("body,units", [
    ({"text": "hello"}, 5),
    ({"text": "\u4f60\u597d"}, 2),
    ({"text": ""}, 1),
    ({"text": 7}, 1),
    ({}, 1),
    (None, 1),
])
def test_text_characters_counts_the_text_and_holds_at_least_one(body, units):
    assert minimax.text_characters(Request(method="POST", query={}, body=body)) == units
