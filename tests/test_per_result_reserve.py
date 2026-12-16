"""A per_result row that declares `cost.reserve` holds what the caller can be billed, and one that
declares `cost.settle.count` settles the rows the provider returned, never above that hold."""

from __future__ import annotations

import json
import math

import httpx
import pytest
from httpx import AsyncClient

from treg import api as A
from treg.application.call.resolve import _platform_estimate_micro
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store

from test_marketplace_call import _dropleads_response, _entries

REFDOMAINS = "seranking.web.linking_domains.list"
LOOKALIKE = "findymail.lookalike.search"


@pytest.fixture
def platform(monkeypatch):
    def enable(provider: str) -> None:
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{provider.upper()}", f"PLATFORM-{provider}")
        monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", provider)
        get_settings.cache_clear()
    yield enable
    get_settings.cache_clear()


def _declare(monkeypatch, endpoint_id: str, **fields) -> None:
    cost = catalog_store.load().by_id[endpoint_id]["cost"]
    for key, value in fields.items():
        monkeypatch.setitem(cost, key, value)


async def _hold_and_charge(clients: AsyncClient, before: int) -> tuple[int, int]:
    entries = (await _entries(clients))[:-before or None]
    reserve = [-e["amount_micro"] for e in entries if e["kind"] == "reserve"]
    settle = [-e["amount_micro"] for e in entries if e["kind"] == "settle"]
    return reserve[0], settle[0]


@pytest.mark.parametrize(("query", "top", "returned", "hold", "charge"), [
    ({"limit": "300"}, 10_000, 250, 300 * 179, 250 * 179),
    ({"limit": "300"}, 10_000, 400, 300 * 179, 300 * 179),
    ({"limit": "99999"}, 1_000, 5, 1_000 * 179, 5 * 179),
    ({}, 10_000, 100, 100 * 179, 100 * 179),
])
async def test_declared_rows_hold_the_asked_limit_and_settle_the_returned_rows(
    clients: AsyncClient, monkeypatch, platform, query, top, returned, hold, charge,
):
    platform("seranking")
    _declare(monkeypatch, REFDOMAINS,
             reserve={"rows": {"param": "queryParams.limit",
                               "default": {"value": 100, "source": "observed"}, "max": top}},
             settle={"count": {"path": "refdomains"}})

    def upstream(request):
        return _dropleads_response(200, {"refdomains": [{"refdomain": f"d{i}.com"} for i in range(returned)]})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.get(f"/call/{REFDOMAINS}", params={"target": "example.com", "mode": "domain", **query})
    assert r.status_code == 200, r.text
    assert int(r.headers["X-Treg-Cost-Micro"]) == charge
    assert await _hold_and_charge(clients, before) == (hold, charge)


async def test_an_undeclared_entity_unit_row_keeps_its_one_entity_hold(
    clients: AsyncClient, monkeypatch, platform,
):
    platform("seranking")
    endpoint = "seranking.web.url.metrics"
    assert "reserve" not in catalog_store.load().by_id[endpoint]["cost"]

    def upstream(request):
        return _dropleads_response(200, {"pages": [{"url": f"https://example.com/{i}"} for i in range(250)]})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.get(f"/call/{endpoint}", params={"target": "example.com", "limit": "300"})
    assert r.status_code == 200, r.text
    assert await _hold_and_charge(clients, before) == (15 * 179, 15 * 179)


@pytest.mark.parametrize(("limit", "hold"), [(15, 2 * 19_800), (20, 2 * 19_800), (21, 3 * 19_800)])
async def test_a_block_priced_row_holds_whole_blocks(
    clients: AsyncClient, monkeypatch, platform, limit, hold,
):
    platform("findymail")
    _declare(monkeypatch, LOOKALIKE,
             reserve={"rows": {"param": "body.limit",
                               "default": {"value": 10, "source": "docs"}, "max": 10_000}},
             reported_charge={"path": "credits_used", "unit": "credit"})
    credits = -(-limit // 10)

    def upstream(request):
        return _dropleads_response(200, {"companies": [{}] * limit, "credits_used": credits})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.post(f"/call/{LOOKALIKE}", json={"seed": "stripe.com", "limit": limit})
    assert r.status_code == 200, r.text
    assert await _hold_and_charge(clients, before) == (hold, credits * 19_800)


@pytest.mark.parametrize(("returned", "charge"), [(0, 0), (1, 179), (5, 179)])
async def test_an_entity_hold_settles_the_returned_rows_up_to_the_entities_asked(
    clients: AsyncClient, monkeypatch, platform, returned, charge,
):
    platform("seranking")
    _declare(monkeypatch, REFDOMAINS, reserve={"entities": {}}, settle={"count": {"path": "refdomains"}})

    def upstream(request):
        return _dropleads_response(200, {"refdomains": [{"refdomain": f"d{i}.com"} for i in range(returned)]})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.get(f"/call/{REFDOMAINS}", params={"target": "example.com", "limit": "300"})
    assert r.status_code == 200, r.text
    assert await _hold_and_charge(clients, before) == (179, charge)


@pytest.mark.parametrize(("params", "returned", "hold", "charge"), [
    ({"keyword": "shoes", "se": "g_us", "size": 300}, 250, 300 * 500, 250 * 500),
    ({"keyword": "shoes", "se": "g_us"}, 100, 100 * 500, 100 * 500),
])
async def test_a_nested_body_param_sizes_the_hold_for_a_provider_row_count(
    clients: AsyncClient, monkeypatch, platform, params, returned, hold, charge,
):
    platform("serpstat")
    endpoint = "serpstat.google.keywords.ideas"
    _declare(monkeypatch, endpoint,
             reserve={"rows": {"param": "body.params.size",
                               "default": {"value": 100, "source": "docs"}, "max": 1000}})

    def upstream(request):
        return _dropleads_response(200, {"id": "1", "result": {"data": [{"keyword": f"k{i}"} for i in range(returned)]}})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.post(f"/call/{endpoint}", json={
            "id": "1", "method": "SerpstatKeywordProcedure.getRelatedKeywords", "params": params})
    assert r.status_code == 200, r.text
    assert await _hold_and_charge(clients, before) == (hold, charge)


_PRICE_DIALS = [
    ("blitzapi.people.search", "max_results", 10, 50),
    ("blitzapi.people.employee-finder", "max_results", 10, 50),
    ("blitzapi.people.waterfall-icp", "max_results", 10, 100),
    ("blitzapi.companies.search", "max_results", 10, 50),
    ("blitzapi.companies.tam-by-jobs", "max_results", 10, 50),
    ("blitzapi.companies.tam-by-people", "max_results", 10, 50),
    ("blitzapi.jobs.search", "max_results", 10, 50),
    ("blitzapi.jobs.company", "max_results", 10, 50),
    ("leadmagic.x.jobs-finder", "per_page", 20, 50),
    ("leadmagic.x.jobs-search-v3", "limit", 50, 50),
    ("leadsforge.companies.lookalike.search", "pageSize", 100, 100),
    ("icypeas.companies.search", "pagination.size", 100, 200),
    ("icypeas.people.search", "pagination.size", 100, 200),
    ("thecompaniesapi.companies.search", "size", 10, 100),
]


@pytest.mark.parametrize(("endpoint_id", "field", "default", "top"), _PRICE_DIALS)
def test_the_hold_follows_the_field_the_provider_reads(endpoint_id, field, default, top):
    """Another field that looks like a row count does not size the hold."""
    catalog = catalog_store.load()
    ep = catalog.by_id[endpoint_id]
    cost = catalog.cost_view(ep["cost"], ep["provider"])
    in_query = "queryParams" in ep["input"]

    def hold(asked) -> int:
        other = {name: 1 for name in ("limit", "count", "num") if name != field}
        document: dict = {}
        if asked is not None:
            head, _, nested = field.partition(".")
            document = {head: {nested: asked} if nested else asked}
        if in_query:
            return _platform_estimate_micro(cost, httpx.QueryParams({**other, **document}))
        return _platform_estimate_micro(cost, httpx.QueryParams(other),
                                        json.dumps({**other, **document}).encode())

    def rows(n: int) -> int:
        return math.ceil(round(cost["usd"] * n * 1_000_000, 9))

    assert hold(None) == rows(default)
    assert hold(1) == rows(1)
    assert hold(top) == rows(top)
    assert hold(float(top)) == rows(top)  # `50.0` is the number 50 to a provider that parses JSON


def test_a_repeated_query_count_holds_the_largest():
    catalog = catalog_store.load()
    ep = catalog.by_id["thecompaniesapi.companies.search"]
    cost = catalog.cost_view(ep["cost"], ep["provider"])
    once = _platform_estimate_micro(cost, httpx.QueryParams({"size": 100}))
    assert _platform_estimate_micro(cost, httpx.QueryParams([("size", "1"), ("size", "100")])) == once


async def test_a_lookalike_search_holds_its_page_size_and_settles_the_returned_companies(
    clients: AsyncClient, monkeypatch, platform,
):
    platform("leadsforge")

    def upstream(request):
        return _dropleads_response(200, {"companies": [{"domain": f"d{i}.com"} for i in range(30)]})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.post("/call/leadsforge.companies.lookalike.search",
                               json={"domains": ["example.com"], "page": 1, "pageSize": 40, "limit": 1})
    assert r.status_code == 200, r.text
    assert await _hold_and_charge(clients, before) == (40 * 24_500, 30 * 24_500)
