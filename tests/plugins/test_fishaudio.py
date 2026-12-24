import pytest

from treg.domain.plugins import Request, fishaudio


@pytest.mark.parametrize("body,units", [
    ({"text": "hello"}, 5),
    ({"text": "\u4f60\u597d"}, 6),
    ({"text": ""}, 1),
    ({"text": 7}, 1),
    ({}, 1),
    (None, 1),
])
def test_text_bytes_counts_the_text_and_holds_at_least_one(body, units):
    assert fishaudio.text_bytes(Request(method="POST", query={}, body=body)) == units
