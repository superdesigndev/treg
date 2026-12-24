import pytest

from treg.domain.plugins import Request, fiber_ai


@pytest.mark.parametrize("body,credits", [
    ({"pageSize": 10}, 12), ({"pageSize": 10, "pageToken": "next"}, 10), ({"pageSize": 10, "pageToken": " "}, 12),
    ({"pageSize": "10"}, 12), ({"pageSize": 0}, 3), ({"pageSize": True}, 27), ({}, 27), (None, 27),
])
def test_natural_language_credits_adds_the_first_page_reading(body, credits):
    assert fiber_ai.natural_language_credits(Request(method="POST", query={}, body=body)) == credits
