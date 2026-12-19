import json

import pytest

from treg.application.call.resolve import QueryValues, price_call
from treg.domain.catalog import store


@pytest.mark.parametrize(("options", "credits"), [
    ({}, 3),
    ({"include": {"html": True, "aioverview": False}}, 3),
    ({"include": {"aioverview": True}}, 5),
    ({"include": {"aioverview": {}}}, 5),
    ({"pages": 3}, 7),
    ({"pages": "3", "include": {"aioverview": True}}, 9),
    ({"pages": 10, "include": {"aioverview": {"markdown": True}}}, 23),
    ({"pages": "invalid"}, 21),
])
def test_bing_search_units_hold_the_requested_pages_and_overview(options, credits):
    catalog = store.load()
    endpoint = catalog.by_id["cloro.bing.serp.organic"]
    body = json.dumps({"country": "US", "query": "treg", **options}).encode()
    price = price_call(endpoint, QueryValues(()), body, set())
    assert price.reported_charge_unit_micro > 0
    assert 0 <= price.estimate_micro - credits * price.reported_charge_unit_micro <= 1
