"""SE Ranking's outcome and cost plugins."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, Request, seranking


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


ROWS = [{"keyword": "a"}, {"keyword": "b"}]


@pytest.mark.parametrize("query,held,body,found", [
    ({"limit": "1000"}, {"request": 1}, ROWS, {"request": 1}),
    ({"limit": "1000"}, {"request": 1}, [], {"request": 1}),
    ({"limit": "1000", "year": "2025"}, {"request": 1}, ROWS, {"request": 1}),
    ({"year": "2025", "month": "6", "limit": "1000"}, {"keyword": 1000}, ROWS, {"keyword": 2}),
    ({"year": "2025", "month": "6", "limit": "5000"}, {"keyword": 1000}, [], {"keyword": 0}),
    ({"year": 2025, "month": 12}, {"keyword": 100}, ROWS, {"keyword": 2}),
    ({"year": "2026", "month": "1", "limit": "5"}, {"keyword": 20}, ROWS, {"request": 1}),
    ({"year": "2026", "month": "1"}, {"keyword": 100}, ROWS, {"request": 1}),
    ({"year": "2099", "month": "6"}, {"keyword": 100}, [], {"request": 1}),
    ({"year": "2025", "month": "6"}, {"keyword": 100}, {"error": "x"}, {"request": 1}),
])
def test_ranked_keywords_bill_a_past_month_by_the_keyword(query, held, body, found):
    request = Request(method="GET", query=query, body=None)
    answer = Answer(status=200, headers={"date": "Thu, 15 Jan 2026 10:00:00 GMT"}, raw=b"", body=body)
    assert seranking.ranked_keywords_held(request) == held
    assert seranking.ranked_keywords_found(request, answer) == found


def test_ranked_keywords_without_a_date_bill_the_month_asked_for():
    request = Request(method="GET", query={"year": "2025", "month": "6"}, body=None)
    assert seranking.ranked_keywords_found(request, _answer(ROWS)) == {"keyword": 2}
