"""`treg.google.serp.maps` takes a city (`location`) or a map center (`coordinates`), so a
city-level search is not run over the whole country."""

from __future__ import annotations

import pytest

from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import paths as P
from treg.domain.catalog.routing.plan import ignored_filters

TEXT = ["crawl4ai.google.serp.maps", "anyapi.google.serp.maps.place", "apify.google.serp.maps"]
POINT = ["dataforseo.x.serp-google-maps-live-advanced", "serpapi.x.google-maps"]


def _sent(cat, eid, ident):
    query, body = cat.adapters[eid].to_upstream(ident, ("q",))
    return {**query, **(body[0] if isinstance(body, list) else body)}


def _ignored(cat, eid, ident, given):
    return ignored_filters(cat.adapters[eid], cat.contracts["google.serp.maps"], ident, given)


def test_without_a_city_the_children_get_what_they_got_before():
    cat = catalog_store.load()
    ident = {"q": "coffee", "country": "ca", "language": "en"}
    assert _sent(cat, "dataforseo.x.serp-google-maps-live-advanced", ident)["location_code"] == 2124
    assert "location_coordinate" not in _sent(cat, "dataforseo.x.serp-google-maps-live-advanced", ident)
    assert _sent(cat, "apify.google.serp.maps", ident)["locationQuery"] == "Canada"
    assert "location" not in _sent(cat, "crawl4ai.google.serp.maps", ident)
    assert "ll" not in _sent(cat, "serpapi.x.google-maps", ident)


def test_a_city_reaches_the_children_that_take_a_place():
    cat = catalog_store.load()
    ident = {"q": "coffee", "country": "ca", "language": "en", "location": "Edmonton, AB"}
    given = {"q", "country", "location"}
    assert _sent(cat, "crawl4ai.google.serp.maps", ident)["location"] == "Edmonton, AB"
    assert _sent(cat, "anyapi.google.serp.maps.place", ident)["location"] == "Edmonton, AB"
    assert _sent(cat, "apify.google.serp.maps", ident)["locationQuery"] == "Edmonton, AB"
    for eid in TEXT:
        assert "location" not in _ignored(cat, eid, ident, given)
    for eid in POINT:
        assert "location" in _ignored(cat, eid, ident, given)


def test_coordinates_replace_the_country_on_the_children_that_take_a_map_center():
    cat = catalog_store.load()
    ident = {"q": "coffee", "country": "ca", "language": "en", "coordinates": "53.5461,-113.4938"}
    given = {"q", "country", "coordinates"}
    dfs = _sent(cat, "dataforseo.x.serp-google-maps-live-advanced", ident)
    assert dfs["location_coordinate"] == "53.5461,-113.4938" and "location_code" not in dfs
    assert _sent(cat, "serpapi.x.google-maps", ident)["ll"] == "@53.5461,-113.4938,12z"
    for eid in POINT:
        assert "coordinates" not in _ignored(cat, eid, ident, given)
    for eid in TEXT:
        assert "coordinates" in _ignored(cat, eid, ident, given)


@pytest.mark.parametrize("value, dfs, ll", [
    ("53.5461, -113.4938, 11z", "53.5461,-113.4938,11z", "@53.5461,-113.4938,11z"),
    ("@-23.5505,-46.6333,13", "-23.5505,-46.6333,13z", "@-23.5505,-46.6333,13z"),
])
def test_coordinate_spellings(value, dfs, ll):
    assert P.maps_coordinate(value) == dfs
    assert P.maps_ll(value) == ll


@pytest.mark.parametrize("value", ["Edmonton", "95,10", "10,200", "10,10,2z", "10,10,25z", "", None, 5])
def test_a_value_that_is_not_a_map_center_keeps_the_country(value):
    assert P.maps_coordinate(value) is None and P.maps_ll(value) is None
    cat = catalog_store.load()
    ident = {"q": "coffee", "country": "ca", "language": "en", "coordinates": value}
    dfs = _sent(cat, "dataforseo.x.serp-google-maps-live-advanced", ident)
    assert dfs["location_code"] == 2124 and "location_coordinate" not in dfs
    assert "ll" not in _sent(cat, "serpapi.x.google-maps", ident)
