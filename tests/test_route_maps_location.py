"""A maps search can be scoped to a map center (`coordinates`); a `coordinates` value that is not a
map center is not sent, and is reported as an ignored filter. Exercised on synthetic adapters, so
the checks follow the mechanism rather than any shipped catalog row."""

from __future__ import annotations

import pytest

from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import contracts as C
from treg.domain.catalog.routing import paths as P
from treg.domain.catalog.routing.plan import ignored_filters


def _adapter(**spec):
    return C.parse_adapters({"adapters": {"p.maps": {
        "accepts": [["q"]], "in": {"q": "body.keyword"}, "out": {"places": "items"},
        "miss": "places == []", **spec}}})["p.maps"]


# A center replaces the country location; an adapter that takes a center as `ll`.
REPLACES = _adapter(in_expr={"body.location_code": "drop_if(dfs_location(country), maps_coordinate(coordinates))",
                             "body.location_coordinate": "maps_coordinate(coordinates)"}, body_array=True)
LL = _adapter(in_expr={"queryParams.ll": "maps_ll(coordinates)"})


def _sent(adapter, ident):
    query, body = adapter.to_upstream(ident, ("q",))
    return {**query, **(body[0] if isinstance(body, list) else body)}


def _ignored(adapter, ident, given):
    return ignored_filters(adapter, catalog_store.load().contracts["google.serp.maps"], ident, given)


def _ident(coordinates=None):
    ident = {"q": "coffee", "country": "ca", "language": "en"}
    return ident if coordinates is None else {**ident, "coordinates": coordinates}


@pytest.mark.parametrize("value, dfs, ll", [
    ("53.5461, -113.4938, 11z", "53.5461,-113.4938,11z", "@53.5461,-113.4938,11z"),
    ("@-23.5505,-46.6333,13", "-23.5505,-46.6333,13z", "@-23.5505,-46.6333,13z"),
    ("53.5461,-113.4938", "53.5461,-113.4938", "@53.5461,-113.4938,12z"),
])
def test_coordinate_spellings(value, dfs, ll):
    assert P.maps_coordinate(value) == dfs
    assert P.maps_ll(value) == ll


@pytest.mark.parametrize("value", ["Edmonton", "95,10", "10,200", "10,10,2z", "10,10,25z", "", None, 5])
def test_a_value_that_is_not_a_map_center_is_not_one(value):
    assert P.maps_coordinate(value) is None and P.maps_ll(value) is None


def test_a_map_center_replaces_the_country_and_is_applied():
    sent = _sent(REPLACES, _ident("53.5461,-113.4938"))
    assert sent["location_coordinate"] == "53.5461,-113.4938" and "location_code" not in sent
    assert "coordinates" not in _ignored(REPLACES, _ident("53.5461,-113.4938"), {"q", "country", "coordinates"})
    assert _sent(LL, _ident("53.5461,-113.4938"))["ll"] == "@53.5461,-113.4938,12z"


def test_without_coordinates_the_country_location_is_sent():
    sent = _sent(REPLACES, _ident())
    assert sent["location_code"] == 2124 and "location_coordinate" not in sent


@pytest.mark.parametrize("value", ["95,10", "Edmonton"])
def test_coordinates_that_are_not_a_map_center_keep_the_country_and_are_reported_ignored(value):
    given = {"q", "country", "coordinates"}
    sent = _sent(REPLACES, _ident(value))
    assert sent["location_code"] == 2124 and "location_coordinate" not in sent
    assert "coordinates" in _ignored(REPLACES, _ident(value), given)
    assert "ll" not in _sent(LL, _ident(value))
    assert "coordinates" in _ignored(LL, _ident(value), given)


@pytest.mark.parametrize("value", ["95,10", "Edmonton"])
def test_every_shipped_adapter_reports_coordinates_it_cannot_send_as_ignored(value):
    """Whatever expression an adapter reads `coordinates` through, a value it cannot send leaves
    the provider a looser question, so the caller must see `coordinates` in ignored_filters."""
    cat = catalog_store.load()
    contract = cat.contracts["google.serp.maps"]
    given = {"q", "country", "coordinates"}
    checked = 0
    for eid, adapter in cat.adapters.items():
        if (cat.by_id.get(eid) or {}).get("capability") != "google.serp.maps":
            continue
        checked += 1
        sent = _sent(adapter, _ident(value))
        sends_center = any(k in sent for k in ("location_coordinate", "ll"))
        assert sends_center or "coordinates" in ignored_filters(adapter, contract, _ident(value), given), eid
    assert checked
