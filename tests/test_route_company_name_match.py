"""`treg.companies.enrich` asked by `name` alone: a hit naming another company does not end the route.

A by-name child can answer with its best fuzzy match. Such a hit is weak: the waterfall goes on,
each attempt billed at its own price, and the first such answer comes back unaltered, marked
`_treg.name_match: false`, only when no hit names the company asked."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from httpx import AsyncClient

from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_routing import _relay_by_provider

EXAMPLES = Path(catalog_store.__file__).parents[2] / "catalog" / "examples"


def _named(eid: str, name: str, domain: str) -> tuple[int, dict]:
    doc = json.loads((EXAMPLES / f"{eid}.json").read_text())
    doc = copy.deepcopy(doc)
    if eid == "getleadsio.companies.enrich":
        doc["company"].update(co_name=name, org_domain=domain, co_website=f"https://{domain}")
    elif eid == "crawl4ai.companies.enrich":
        doc["data"].update(name=name, domain=domain)
    else:
        raise KeyError(eid)
    return 200, doc


@pytest.fixture
def two_name_children_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "getleadsio,crawl4ai")
    monkeypatch.setenv("TREG_PLATFORM_KEY_GETLEADSIO", "test-key")
    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "test-key")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


PREFER = {"X-Treg-Route-Prefer": "getleadsio,crawl4ai"}


@pytest.mark.parametrize("registered", ["Northwind Traders, Inc.", "Northwind Traders Technologies, Inc."])
async def test_a_hit_naming_the_company_asked_ends_the_call(clients: AsyncClient, two_name_children_on, monkeypatch,
                                                            registered):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"getleads": [_named("getleadsio.companies.enrich", registered, "northwind.example")]}, seen))
    r = await clients.post("/call/treg.companies.enrich", json={"name": "Northwind Traders"}, headers=PREFER)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [s[0] for s in seen] == ["getleads"]
    assert d["_treg"]["outcome"] == "hit" and d["_treg"]["name_match"] is True
    assert d["output"]["name"] == registered


async def test_a_hit_naming_another_company_lets_a_later_matching_hit_win(clients: AsyncClient, two_name_children_on,
                                                                        monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "getleads": [_named("getleadsio.companies.enrich", "Northwind Traders Home Services", "nths.example")],
        "crawl4ai": [_named("crawl4ai.companies.enrich", "Northwind Traders", "northwind.example")],
    }, seen))
    before = await _balance(clients)
    r = await clients.post("/call/treg.companies.enrich", json={"name": "Northwind Traders"}, headers=PREFER)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [s[0] for s in seen] == ["getleads", "crawl4ai"], "the other-company hit did not end the route"
    assert d["output"]["name"] == "Northwind Traders" and d["_treg"]["served_by"] == "crawl4ai.companies.enrich"
    assert d["_treg"]["outcome"] == "hit" and d["_treg"]["name_match"] is True
    assert [t["outcome"] for t in d["_treg"]["tried"]] == ["weak", "hit"]
    assert d["_treg"]["tried"][0]["detail"] == "names another company than the one asked"
    total = int(r.headers["X-Treg-Cost-Micro"])
    assert total == d["_treg"]["charged_micro"]
    assert before - await _balance(clients) == total


async def test_no_matching_hit_returns_the_first_other_company_answer_marked(clients: AsyncClient, two_name_children_on,
                                                                            monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "getleads": [_named("getleadsio.companies.enrich", "Northwind Traders Home Services", "nths.example")],
        "crawl4ai": [_named("crawl4ai.companies.enrich", "Traders North", "tradersnorth.example")],
    }, seen))
    r = await clients.post("/call/treg.companies.enrich", json={"name": "Northwind Traders"}, headers=PREFER)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [s[0] for s in seen] == ["getleads", "crawl4ai"]
    assert d["output"]["name"] == "Northwind Traders Home Services", "the first paid answer, unaltered"
    assert d["raw"]["company"]["co_name"] == "Northwind Traders Home Services"
    assert d["_treg"]["served_by"] == "getleadsio.companies.enrich"
    assert d["_treg"]["outcome"] == "weak" and r.headers["X-Treg-Route-Outcome"] == "weak"
    assert d["_treg"]["name_match"] is False


async def test_a_refused_next_reserve_keeps_the_other_company_answer(clients: AsyncClient, two_name_children_on,
                                                                     monkeypatch):
    """The balance covers the first hit but not the next provider: the answer already paid for
    comes back marked, instead of a 402 that would drop it."""
    from sqlalchemy import select

    from treg.domain import money as ledger
    from treg.infra.db import session_maker
    from treg.models import Org

    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    seen = []
    answer = _relay_by_provider(
        {"getleads": [_named("getleadsio.companies.enrich", "Northwind Traders Home Services", "nths.example")]}, seen)

    async def relay(*args, **kwargs):
        response = await answer(*args, **kwargs)
        async with session_maker() as db:
            left = (await db.execute(select(Org.balance_micro).where(Org.id == org_id))).scalar_one()
            await ledger.reserve(db, org_id, "spend what the first hold left", left)
        return response

    monkeypatch.setattr(call_service, "relay", relay)
    r = await clients.post("/call/treg.companies.enrich", json={"name": "Northwind Traders"}, headers=PREFER)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [s[0] for s in seen] == ["getleads"]
    assert d["output"]["name"] == "Northwind Traders Home Services"
    assert d["_treg"]["outcome"] == "weak" and d["_treg"]["name_match"] is False
    assert [t["outcome"] for t in d["_treg"]["tried"]] == ["weak", "skipped"]
    assert d["_treg"]["tried"][1]["detail"] == "refused by treg: insufficient_balance"
    assert int(r.headers["X-Treg-Cost-Micro"]) == d["_treg"]["charged_micro"] > 0


async def test_waterfall_off_keeps_the_other_company_hit_and_says_so(clients: AsyncClient, two_name_children_on,
                                                                    monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"getleads": [_named("getleadsio.companies.enrich", "Northwind Traders Home Services", "nths.example")]}, seen))
    r = await clients.post("/call/treg.companies.enrich", json={"name": "Northwind Traders"},
                           headers={**PREFER, "X-Treg-Route-Waterfall": "0"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert [s[0] for s in seen] == ["getleads"]
    assert d["_treg"]["outcome"] == "hit" and d["_treg"]["name_match"] is False


async def test_a_domain_lookup_is_not_judged_by_name(clients: AsyncClient, two_name_children_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"getleads": [_named("getleadsio.companies.enrich", "Northwind Traders Home Services", "nths.example")]}, seen))
    r = await clients.post("/call/treg.companies.enrich", json={"domain": "nths.example", "name": "Northwind Traders"},
                           headers=PREFER)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["_treg"]["outcome"] == "hit" and "name_match" not in d["_treg"]


@pytest.mark.parametrize(("asked", "got", "match"), [
    ("Berkshire Hathaway", "Berkshire Hathaway HomeServices", False),
    ("Berkshire Hathaway", "Berkshire Hathaway Inc.", True),
    ("Carolina Build Inc", "Build Carolina", False),
    ("Thwine Ruou Vang", "Ruou Xach Tay", False),
    ("Stripe", "stripe, LLC", True),
    ("The Coca-Cola Company", "Coca Cola", True),
    ("McDonald's", "McDonalds", True),
    ("Nestlé", "Nestle S.A.", True),
    ("Acme L.L.C.", "Acme", True),
    ("Johnson & Johnson", "Johnson", False),
    ("Acme Labs", "Acme Software", False),
    ("Acme Labs", "Labs", False),
])
def test_company_names_match_across_legal_forms_only(asked, got, match):
    contract = catalog_store.load().contracts["companies.enrich"]
    assert call_route._company_name_match(contract, {"name": asked}, {"name": asked}, {"name": got}) is match


BRAND_AND_REGISTERED_NAME = [
    ("Uber", "Uber Technologies, Inc."),
    ("Palantir", "Palantir Technologies Inc."),
    ("Akamai", "Akamai Technologies, Inc."),
    ("Dell", "Dell Technologies Inc."),
    ("Zebra", "Zebra Technologies Corporation"),
    ("Keysight", "Keysight Technologies, Inc."),
    ("Lumen", "Lumen Technologies, Inc."),
    ("Agilent Technologies, Inc.", "Agilent"),
    ("Micron", "Micron Technology, Inc."),
    ("Marvell", "Marvell Technology, Inc."),
    ("Seagate Technology", "Seagate"),
    ("Notion", "Notion Labs, Inc."),
    ("Grafana", "Grafana Labs"),
    ("Dapper", "Dapper Labs, Inc."),
    ("Ripple Labs Inc.", "Ripple"),
    ("Unity", "Unity Software Inc."),
    ("Guidewire", "Guidewire Software, Inc."),
    ("Paycom", "Paycom Software, Inc."),
    ("Veeam Software", "Veeam"),
    ("Check Point", "Check Point Software Technologies Ltd."),
]

TWO_COMPANIES = [
    ("Berkshire Hathaway", "Berkshire Hathaway HomeServices"),
    ("Berkshire Hathaway", "Berkshire Hathaway Energy"),
    ("Delta", "Delta Dental"),
    ("Delta", "Delta Electronics, Inc."),
    ("Apple", "Apple Leisure Group"),
    ("Apple", "Apple Bank"),
    ("Mercury", "Mercury Systems, Inc."),
    ("Epic Games", "Epic Systems Corporation"),
    ("Riot", "Riot Platforms, Inc."),
    ("Volvo", "Volvo Group"),
    ("Meta", "Meta Materials Inc."),
    ("Square", "Square Enix Holdings Co., Ltd."),
    ("Zoom", "ZoomInfo Technologies Inc."),
    ("Constellation", "Constellation Brands, Inc."),
    ("Cox", "Cox Communications"),
    ("Tata", "Tata Motors Limited"),
    ("Virgin", "Virgin Atlantic"),
    ("United", "United Rentals, Inc."),
    ("Mitsubishi", "Mitsubishi Electric Corporation"),
    ("Amazon", "Amazon Web Services, Inc."),
]


@pytest.mark.parametrize(("asked", "got", "match"), [
    *((asked, got, True) for asked, got in BRAND_AND_REGISTERED_NAME),
    *((asked, got, False) for asked, got in TWO_COMPANIES),
])
def test_a_brand_matches_its_registered_name_and_no_other_company(asked, got, match):
    contract = catalog_store.load().contracts["companies.enrich"]
    for a, b in ((asked, got), (got, asked)):
        assert call_route._company_name_match(contract, {"name": a}, {"name": a}, {"name": b}) is match
