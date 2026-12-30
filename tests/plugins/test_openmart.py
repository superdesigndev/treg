import json

import pytest

from treg.domain.plugins import Answer, Request, openmart


def _req(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _answer(doc: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(doc).encode(), body=doc)


@pytest.mark.parametrize(("limit", "credits"), [
    (1, 1), (3, 1), (4, 2), (10, 3), (11, 4), (25, 8),
    (26, 8), (1000, 8), (None, 8), (0, 8), (-5, 1), (True, 8), (5.0, 8), ("5", 8),
])
def test_limit_held_rounds_three_credits_per_ten_requested_records_up_to_25(limit, credits):
    assert openmart.limit_held(_req({"query": "coffee", "limit": limit})) == credits


def test_limit_held_without_an_object_body_holds_25_records():
    assert openmart.limit_held(_req(None)) == 8
    assert openmart.limit_held(_req([1, 2])) == 8


@pytest.mark.parametrize(("body", "credits"), [
    ({"pagination": {"limit": 4}}, 2), ({"pagination": {"limit": 25}}, 8), ({"pagination": {}}, 8),
    ({"pagination": 4}, 8), ({"limit": 4}, 8), (None, 8),
])
def test_page_limit_held_reads_pagination_limit(body, credits):
    assert openmart.page_limit_held(_req(body)) == credits


@pytest.mark.parametrize(("body", "credits"), [
    (["a"], 1), (["a", "b", "c"], 1), (["a"] * 4, 2), (["a"] * 25, 8), (["a"] * 40, 8), ([], 8),
    ({"ids": ["a"]}, 8), (None, 8),
])
def test_ids_held_counts_the_requested_ids(body, credits):
    assert openmart.ids_held(_req(body)) == credits


@pytest.mark.parametrize(("check", "body", "parameter"), [
    (openmart.limit_capped, {"limit": 1}, None),
    (openmart.limit_capped, {"limit": 25}, None),
    (openmart.limit_capped, {"limit": 26}, "body.limit"),
    (openmart.limit_capped, {"limit": 0}, "body.limit"),
    (openmart.limit_capped, {"limit": "5"}, "body.limit"),
    (openmart.limit_capped, {"limit": True}, "body.limit"),
    (openmart.limit_capped, {}, "body.limit"),
    (openmart.page_limit_capped, {"pagination": {"limit": 25}}, None),
    (openmart.page_limit_capped, {"pagination": {"limit": 26}}, "body.pagination.limit"),
    (openmart.page_limit_capped, {"limit": 5}, "body.pagination.limit"),
    (openmart.ids_capped, ["a"] * 25, None),
    (openmart.ids_capped, ["a"] * 26, "body"),
    (openmart.ids_capped, [], "body"),
    (openmart.ids_capped, {}, "body"),
])
def test_platform_checks_take_an_explicit_count_from_1_to_25(check, body, parameter):
    reason = check(_req(body))
    if parameter is None:
        assert reason is None
    else:
        assert reason["parameter"] == parameter
        assert "from 1 to 25" in reason["message"]


@pytest.mark.parametrize(("doc", "credits"), [
    ([], 0), ([{"id": "1"}], 1), ([{}] * 4, 2), ({"data": [{}] * 10}, 3), ({"data": [None, {}]}, 1),
    ({"data": [{}] * 30}, 9), ({"data": {}}, None), ({"detail": "x"}, None), ("x", None), (None, None),
])
def test_records_billed_counts_a_bare_array_or_data(doc, credits):
    assert openmart.records_billed(_req({}), _answer(doc)) == credits


@pytest.mark.parametrize(("doc", "credits"), [
    ({"data": []}, 0), ({"data": [{}, {}]}, 1), ({"data": [{}] * 11}, 4), ([{}], None), ({"data": None}, None),
])
def test_brands_billed_counts_data_only(doc, credits):
    assert openmart.brands_billed(_req({}), _answer(doc)) == credits


@pytest.mark.parametrize(("doc", "credits"), [
    ({}, 0), ({"a": {}, "b": {}}, 1), ({"a": {}, "b": None}, 1), ({str(i): {} for i in range(4)}, 2),
    ([], None), (None, None),
])
def test_lookups_billed_counts_the_records_the_map_returns(doc, credits):
    assert openmart.lookups_billed(_req(["a", "b"]), _answer(doc)) == credits
