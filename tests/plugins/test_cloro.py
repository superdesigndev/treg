import json

import pytest

from treg.application.call import cost
from treg.application.call.resolve import QueryValues, price_call
from treg.domain.catalog import store
from treg.domain.money import settlement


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
    assert price.estimate_micro == credits * price.reported_charge_unit_micro


@pytest.mark.parametrize("options", [
    {"pages": 10, "include": {"aioverview": True}},
    {"pages": 10},
    {"pages": 2},
])
def test_bing_search_requests_within_the_hold_max_are_accepted(options):
    catalog = store.load()
    endpoint = catalog.by_id["cloro.bing.serp.organic"]
    body = json.dumps({"country": "US", "query": "treg", **options}).encode()
    cost.require_plugin_max(endpoint, catalog, settlement.request_evidence([], body))
