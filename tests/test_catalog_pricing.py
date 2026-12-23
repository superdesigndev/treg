"""Catalog price tables in server-rendered CLI text and the public cost shape."""

from __future__ import annotations

import pytest
from toon_format import decode

from treg.domain.catalog import pricing, store
from treg.routers.views import catalog as views
from treg.routers.views import toon

BASIC = {"path": "body.extract_depth", "op": "equals", "value": "basic"}
ABSENT = {"path": "body.extract_depth", "op": "absent"}
EMPTY = {"path": "query.instructions", "op": "empty"}
PRICE = {"table": [{"when": [BASIC], "value": "0.2"}], "fallback": {"value": "0.5"}}
COST = {"table": [{"when": {"body.extract_depth": "basic"}, "value": 0.2}], "fallback": {"value": 0.5}}


@pytest.mark.parametrize("predicate, expected", [
    (BASIC, "extract_depth=basic"),
    ({"path": "query.kind", "op": "in", "value": ["a", "b", 3]}, "kind in a|b|3"),
    ({"path": "query.q", "op": "contains", "value": "facet"}, 'q contains "facet"'),
    ({"path": "body.cursor", "op": "present"}, "cursor sent"),
    (ABSENT, "extract_depth not sent"),
    (EMPTY, "instructions empty"),
    ([BASIC, {"path": "body.options.full", "op": "equals", "value": False}],
     "extract_depth=basic · options.full=False"),
    ({"any": [BASIC, ABSENT]}, "extract_depth=basic or not sent"),
    ({"any": [ABSENT, {"path": ABSENT["path"], "op": "empty"}]}, "extract_depth not sent or empty"),
    ([BASIC, {"any": [EMPTY, {"path": "query.cursor", "op": "present"}]}],
     "extract_depth=basic · (instructions empty or cursor sent)"),
    ({"any": [[BASIC, EMPTY], ABSENT]}, "((extract_depth=basic · instructions empty) or extract_depth not sent)"),
])
def test_condition_text(predicate, expected):
    assert pricing.condition_text(predicate) == expected


def test_no_table():
    assert pricing.price_table({}, None) == {}
    assert pricing.price_table({}, {"value": 1}) == {}
    assert pricing.price_table({"price": {"rates": {"pages": "1"}}}, {"fallback": {"value": 2}}) == {}


def test_times_and_minimum_in_either_spelling():
    row = {"times": "query.limit", "times_min": 0}
    price = {**PRICE, "table": [{**PRICE["table"][0], **row}]}
    cost = {**COST, "table": [{**COST["table"][0], **row, "times": "queryParams.limit"}]}
    expected = [{"when": "extract_depth=basic", "price": "$0.2 × limit (from 0)"},
                {"when": "fallback (ceiling)", "price": "$0.5"}]
    assert pricing.price_table({"price": price}, None)["price_table"] == expected
    assert pricing.price_table({}, cost)["price_table"] == expected


def test_fallback_below_a_matched_price_is_not_a_ceiling():
    price = {**PRICE, "fallback": {"value": "0.1"}, "currency": "credit"}
    assert pricing.price_table({"price": price}, None)["price_table"][-1] == {"when": "fallback", "price": "0.1 credit"}


@pytest.mark.parametrize("usage, expected", [
    ({"path": "response.usage.units"}, "usage.units"),
    ({"terms": [{"path": "response.usage.input", "rate": "1"}, {"path": "response.usage.output", "rate": "2"}]},
     "usage.input, usage.output at their rates"),
])
def test_native_usage_keeps_the_same_words_and_response_relative_paths(usage, expected):
    ep = {"price": PRICE, "settle": {"usage": {**usage, "unit": "credit"}}}
    assert pricing.price_table(ep, None)["settle"] == (
        f"usage: the matched row is reserved; the provider's reported {expected} is what you pay, "
        "which can exceed the reserve when the provider applies a minimum charge")


@pytest.mark.parametrize("source, where", [
    ({"header": "x-count", "unit": "quota_row"}, "quota rows the provider reports in the x-count header"),
    ({"path": "response.usage.credits", "unit": "credit"}, "credits the provider reports in field usage.credits"),
])
@pytest.mark.parametrize("missing, miss, fallback", [
    ({"missing": 0}, "charged", "A missing figure costs nothing"),
    ({}, "free", "Without a figure, you pay the reserve only when the call finds something"),
    ({}, "charged", "Without a figure, you pay the reserve even when the call finds nothing"),
    ({}, 1, "you pay for 1 record, up to the reserve"),
])
def test_reported_charge_takes_priority_over_miss_rules(source, where, missing, miss, fallback):
    ep = {"price": {**PRICE, "unit": "record"}, "bill": {"miss": miss}, "settle": {"reported": source | missing}}
    assert pricing.price_table(ep, None)["settle"] == (
        f"reported: the matched row is reserved. You pay the {where}, found or not. This can exceed the reserve. "
        + ("Without a figure, you pay the reserve on success. If the call finds nothing, " if miss == 1 else "")
        + fallback)


def test_legacy_reported_charge_falls_back_to_the_table_fallback():
    cost = {**COST, "type": "per_call", "reported_charge": {"path": "billing.cost", "unit": "usd"}}
    assert pricing.price_table({}, cost)["settle"] == (
        "reported: the matched row is reserved. You pay the USD the provider reports in field billing.cost, "
        "found or not. This can exceed the reserve. Without a figure, a billable answer costs the fallback price")


def test_count_distinguishes_an_empty_list_from_a_missing_list_and_keeps_the_base_fee():
    ep = {"price": PRICE, "settle": {"count": {"path": "response.results"}}}
    line = pricing.price_table(ep, None)["settle"]
    assert line == ("count: the matched row is reserved per result. You pay for returned results. "
                    "An empty list costs nothing. A billable answer without the list costs the reserve")
    assert pricing.price_table({}, {**COST, "settle": {"count": {"path": "results"}}})["settle"] == line
    with_base = {**ep, "price": {**PRICE, "base": "0.05"}, "bill": {"miss": "charged"}}
    line = pricing.price_table(with_base, None)["settle"]
    assert "plus a base fee of $0.05 per charged answer" in line
    assert "An empty list adds no result charges" in line and "without the list costs the reserve" in line


def test_plugin_prices_quantities_at_settlement():
    ep = {"price": PRICE, "settle": {"plugin": "demo.quantities"}}
    assert pricing.price_table(ep, None)["settle"] == (
        "plugin: the matched row is reserved. The provider's quantities are priced at settlement")


@pytest.mark.parametrize("miss, legacy, expected", [
    ("free", {"type": "per_success"}, "reserved at submission and charged when the task succeeds"),
    ("charged", {"type": "per_call"}, "charged even when the call finds nothing"),
    ("charged", {"type": "per_success", "bills_miss": True}, "charged even when the call finds nothing"),
    (1, {"type": "per_result", "bills_miss": True, "miss_units": 1}, "you pay for 1 record, up to the reserve"),
    (2, {"type": "per_result", "bills_miss": True, "miss_units": 2}, "you pay for 2 records, up to the reserve"),
])
def test_hold_uses_the_miss_rule(miss, legacy, expected):
    ep = {"price": {**PRICE, "unit": "record"}, "bill": {"miss": miss}, "settle": None}
    line = pricing.price_table(ep, None)["settle"]
    assert line.endswith(expected)
    assert pricing.price_table({}, {**COST, "unit": "record", **legacy})["settle"] == line


def test_every_catalog_table_is_shown_and_only_inaccurate_settlement_lines_change():
    cat = store.load()
    for ep in cat.by_id.values():
        cost = cat.cost_view(ep.get("cost"), ep["provider"])
        price = ep.get("price") or cost or {}
        if not price.get("table"):
            continue
        old = views.price_table_view(cost)
        new = pricing.price_table(ep, cost)
        assert len(new["price_table"]) == len(price["table"]) + 1, ep["id"]
        assert new["settle"] and all(row["when"] and row["price"] for row in new["price_table"]), ep["id"]
        if old:
            assert new["price_table"] == old["price_table"], ep["id"]
        else:
            assert "table" not in cost and ep["price"]["table"], ep["id"]

        settle = ep.get("settle") or {}
        reported = settle.get("reported") or cost.get("reported_charge")
        if reported:
            source = reported.get("header") or reported["path"].removeprefix("response.")
            assert new["settle"].startswith("reported:") and source in new["settle"], ep["id"]
            assert "found or not" in new["settle"] and "can exceed the reserve" in new["settle"], ep["id"]
        elif "count" in settle:
            assert new["settle"].startswith("count:"), ep["id"]
        elif "plugin" in settle:
            assert new["settle"].startswith("plugin:"), ep["id"]
        elif cost.get("type") == "per_call" and cost.get("settle") != "usage":
            assert "charged even when the call finds nothing" in new["settle"], ep["id"]
        elif old:
            assert toon.printed(new).encode() == toon.printed(old).encode(), ep["id"]


@pytest.mark.parametrize("endpoint_id, when, settlement, public_table", [
    ("tavily.web.crawl", "extract_depth=basic or not sent", "reserved per result", False),
    ("companyenrich.companies.search", "expand not sent", "x-credit-cost header", False),
    ("descovo.people.email.find", "mode=turbo", "field credits.charged", True),
])
async def test_catalog_get_enriches_only_the_server_rendered_text(clients, endpoint_id, when, settlement, public_table):
    path = f"/catalog/endpoints/{endpoint_id}"
    response = await clients.get(path, headers={"X-Treg-View": "1"})
    assert response.status_code == 200 and response.headers["X-Treg-View"] == "1"
    body = response.json()["data"]
    ep = body["endpoint"]
    plain = (await clients.get(path)).json()["endpoint"]
    assert ep["cost"] == plain["cost"] and ("table" in ep["cost"]) == public_table
    assert {"price_table", "settle"}.isdisjoint(ep) and {"price_table", "settle"}.isdisjoint(plain)
    page = decode(response.json()["text"])
    assert when in [row["when"] for row in page["price_table"]]
    assert settlement in page["settle"]

    args = dict(access=None, pinned=lambda _: None, limit=None, base_url="")
    direct, _ = views.endpoint(body, **args)
    assert {k: direct[k] for k in ("price_table", "settle") if k in direct} == views.price_table_view(ep["cost"])
    empty, _ = views.endpoint(body, **args, price_table={})
    assert {"price_table", "settle"}.isdisjoint(empty)


@pytest.mark.parametrize("fields, expected", [
    ({"reported_charge": {"path": "usage", "unit": "usd"}},
     {"kind": "estimated", "unit": "call", "usd": 1}),
    ({"usd": 0.000000001, "type": "per_result"},
     {"kind": "fixed", "unit": "result", "usd": 0.000000001}),
    ({"usd": 0, "trial_calls_per_team_day": 12},
     {"kind": "trial", "usd": 0, "unit": "call", "calls_per_team_day": 12}),
    ({"usd_min": 0.02}, {"kind": "range", "usd": None, "unit": "call", "min_usd": 0.02, "max_usd": 1}),
    ({"display_unit": "page", "display_usd": 0.002}, {"kind": "fixed", "unit": "page", "usd": 0.002}),
    ({"rate_unit": "s", "rate_usd_min": 0.02, "rate_usd": 0.03},
     {"kind": "range", "unit": "second", "usd": None, "min_usd": 0.02, "max_usd": 0.03}),
    ({"settle": "usage"}, {"kind": "up_to", "unit": "call", "usd": None, "max_usd": 1}),
    ({"display_unit": "page", "display_usd": 0.1, "display_suffix": "+"},
     {"kind": "from", "unit": "page", "usd": None, "min_usd": 0.1}),
])
def test_rate_card_unit(fields, expected):
    cost = {"usd": 1, "type": "per_call", **fields}
    assert pricing.unit_price(cost, True) == expected
    assert pricing.unit_price(cost, False) == {"kind": "own_key", "usd": None}


async def test_public_pricing(clients, monkeypatch):
    clients.headers.pop("X-Treg-Token")
    clients.cookies.clear()
    response = await clients.get("/catalog/pricing")
    assert response.status_code == 200
    assert "public" in response.headers["cache-control"]
    data = response.json()
    assert data["currency"] == "USD"
    cat = store.load()
    expected = {e["id"] for e in cat.endpoints if store.browsable(e) and not store.paused(e)
                and not e.get("status")}
    ids = []
    for group in data["groups"]:
        assert group["platform"] in data["platforms"]
        parent = cat.by_id.get(group["route_id"], {})
        for row in group["endpoints"]:
            ids.append(row["id"])
            assert row["provider"] in data["providers"]
            assert row["routed"] == (row["id"] in parent.get("routed_children", []))
            assert set(row) == {"id", "provider", "name", "routed", "price"}
            assert group["capability"] == cat.by_id[row["id"]].get("capability")
    assert sorted(ids) == sorted(expected)
    tag = {"If-None-Match": response.headers["etag"]}
    assert (await clients.get("/catalog/pricing", headers=tag)).status_code == 304
    paused = next(iter(data["providers"]))
    monkeypatch.setattr(store, "paused_providers", lambda: frozenset({paused}))
    updated = await clients.get("/catalog/pricing", headers=tag)
    assert updated.status_code == 200
    assert paused not in updated.json()["providers"]
