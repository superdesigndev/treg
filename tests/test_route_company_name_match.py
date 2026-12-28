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
        {"getleads": [_named("getleadsio.companies.enrich", registered, "northwindtraders.example")]}, seen))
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
    ("Uber", "Uber Technologies, Inc.", "uber.com", True),
    ("Palantir", "Palantir Technologies Inc.", "palantir.com", True),
    ("Akamai", "Akamai Technologies, Inc.", "akamai.com", True),
    ("Dell", "Dell Technologies Inc.", "dell.com", True),
    ("Zebra", "Zebra Technologies Corporation", "zebra.com", True),
    ("Keysight", "Keysight Technologies, Inc.", "keysight.com", True),
    ("Lumen", "Lumen Technologies, Inc.", "lumen.com", True),
    ("Agilent", "Agilent Technologies, Inc.", "agilent.com", True),
    ("Micron", "Micron Technology, Inc.", "micron.com", True),
    ("Marvell", "Marvell Technology, Inc.", "marvell.com", True),
    ("Seagate", "Seagate Technology", "seagate.com", True),
    ("Notion", "Notion Labs, Inc.", "notion.so", True),
    ("Grafana", "Grafana Labs", "grafana.com", True),
    ("Dapper", "Dapper Labs, Inc.", "dapperlabs.com", False),
    ("Ripple", "Ripple Labs Inc.", "ripple.com", True),
    ("Unity", "Unity Software Inc.", "unity.com", True),
    ("Guidewire", "Guidewire Software, Inc.", "guidewire.com", True),
    ("Paycom", "Paycom Software, Inc.", "paycom.com", True),
    ("Veeam", "Veeam Software", "veeam.com", True),
    ("Check Point", "Check Point Software Technologies Ltd.", "checkpoint.com", True),
]

TWO_COMPANIES = [
    ("Berkshire Hathaway", "Berkshire Hathaway HomeServices", "berkshirehathawayhs.com"),
    ("Berkshire Hathaway", "Berkshire Hathaway Energy", "brkenergy.com"),
    ("Delta", "Delta Dental", "deltadental.com"),
    ("Delta", "Delta Electronics, Inc.", "deltaww.com"),
    ("Apple", "Apple Leisure Group", "appleleisuregroup.com"),
    ("Apple", "Apple Bank", "applebank.com"),
    ("Mercury", "Mercury Systems, Inc.", "mrcy.com"),
    ("Epic", "Epic Systems Corporation", "epic.com"),
    ("Bentley", "Bentley Systems, Incorporated", "bentley.com"),
    ("Riot", "Riot Platforms, Inc.", "riotplatforms.com"),
    ("Volvo", "Volvo Group", "volvogroup.com"),
    ("Meta", "Meta Materials Inc.", "metamaterial.com"),
    ("Square", "Square Enix Holdings Co., Ltd.", "square-enix.com"),
    ("Zoom", "ZoomInfo Technologies Inc.", "zoominfo.com"),
    ("Constellation", "Constellation Brands, Inc.", "cbrands.com"),
    ("Cox", "Cox Communications", "cox.com"),
    ("Tata", "Tata Motors Limited", "tatamotors.com"),
    ("Virgin", "Virgin Atlantic", "virginatlantic.com"),
    ("United", "United Rentals, Inc.", "unitedrentals.com"),
    ("Amazon", "Amazon Web Services, Inc.", "aws.amazon.com"),
    ("United", "United Technologies Corporation", "utc.com"),
    ("United Technologies", "United", "united.com"),
    ("Constellation", "Constellation Software Inc.", "csisoftware.com"),
    ("Constellation", "Constellation Software Inc.", "constellation.software"),
    ("Constellation Software", "Constellation", "constellation.com"),
    ("Bell", "Bell Labs", "bell-labs.com"),
    ("Bell Labs", "Bell", "bell.ca"),
]


@pytest.mark.parametrize(("asked", "got", "domain", "match"), [
    *BRAND_AND_REGISTERED_NAME,
    *((asked, got, domain, False) for asked, got, domain in TWO_COMPANIES),
    ("Uber", "Uber Technologies, Inc.", "https://www.uber.co.uk/", True),
    ("Uber", "Uber Technologies, Inc.", None, False),
    ("Uber", "Uber Technologies, Inc.", "uber.github.io", False),
    ("Uber Technologies", "Uber", "uber.com", False),
])
def test_a_brand_matches_its_registered_name_only_at_its_own_domain(asked, got, domain, match):
    contract = catalog_store.load().contracts["companies.enrich"]
    core = {"name": got, "domain": domain}
    assert call_route._company_name_match(contract, {"name": asked}, {"name": asked}, core) is match
