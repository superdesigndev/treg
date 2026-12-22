"""What a routed call sends for the words a caller really writes: an industry in another LinkedIn
spelling."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient

from treg import mcp
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import paths as P
from treg.domain.catalog.routing.contracts import canonical_identity
from treg.domain.catalog.routing.plan import candidates_for

from test_marketplace_call import platform_on  # noqa: F401
from test_routing import _relay_by_provider

COMPANIES = "treg.companies.search"


@pytest.fixture
def industry_lists_on(monkeypatch, platform_on):
    for p in ("HUNTER", "LEADOCEAN"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "hunter,leadocean")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _industry_relay(seen):
    return _relay_by_provider({"hunter": [(200, {"data": [], "meta": {"results": 0}})],
                               "leadocean": [(200, {"data": [], "meta": {"total": 0}})]}, seen)


@pytest.mark.parametrize("asked, hunter, leadocean", [
    ("airlines/aviation", ["Airlines and Aviation"], "Airlines/Aviation"),
    ("Technology, Information and Internet", ["Technology, Information and Internet"], "Technology; Information and Internet"),
    ("Movies, Videos and Sound", ["Movies, Videos and Sound"], "Movies; Videos; and Sound"),
    (["Retail", "Narnian Crafts"], ["Retail"], "Retail"),
    ("Education", ["Education"], "Education"),
    ("Medical Devices", ["Medical Devices"], "Medical Device"),
    ("Writing and Editing", ["Writing and Editing"], "Writing and Editing"),
])
async def test_each_provider_gets_an_industry_in_its_own_spelling(
        clients: AsyncClient, industry_lists_on, monkeypatch, asked, hunter, leadocean):
    seen = []
    monkeypatch.setattr(call_service, "relay", _industry_relay(seen))
    r = await clients.post(f"/call/{COMPANIES}", json={"industry": asked, "country": "NL"})
    assert r.status_code == 200, r.text
    sent = {s[0]: s for s in seen}
    assert sent["hunter"][3]["industry"] == {"include": hunter}
    assert sent["leadocean"][2]["industry"] == leadocean


@pytest.mark.parametrize("industry", [
    {"industry": "Narnian Crafts"},
    {"industry": "Retail", "exclude_industry": ["Software Development", "Narnian Crafts"]},
])
def test_a_provider_with_a_closed_industry_list_is_not_asked_without_the_industry(industry):
    """The country alone would bring back companies of every industry, or the excluded ones."""
    cat = catalog_store.load()
    contract = cat.contracts["companies.search"]
    identity, _ = canonical_identity(contract, {"country": "NL", **industry})
    kept, dropped = candidates_for(contract, cat.for_capability("companies.search"), cat.adapters, identity)
    why = {d["endpoint_id"]: d["why"] for d in dropped}
    closed = {"hunter.discover-companies", "leadocean.companies.search"}
    assert not closed & {ep["id"] for ep, _, _ in kept}
    assert all(list(industry)[-1] in why[eid] for eid in closed), why
    assert "companyenrich.companies.search" in {ep["id"] for ep, _, _ in kept}


def test_a_legacy_industry_is_asked_by_its_name_now():
    ask = lambda v, fn="hunter_industry": P.evaluate(f"{fn}(i)", {"i": v})  # noqa: E731
    assert ask("marketing and advertising") == ["Advertising Services"]
    assert ask("Judiciary") == ["Administration of Justice"], "never an industry only filed near it"
    assert ask("automotive") == ["Automotive"] and ask("Consumer Goods") == ["Consumer Goods"]
    assert ask(["Retail", "Narnian Crafts"], "hunter_industry_all") is None


@pytest.mark.parametrize("fn", ["hunter_industry", "leadocean_industry"])
def test_every_linkedin_label_current_or_legacy_is_on_the_provider_list(fn):
    table = json.loads((Path(catalog_store.__file__).parents[2] / "catalog" / "linkedin_industries_v1.json").read_text())
    assert [x for x in {**table, **dict.fromkeys(table.values())} if not P.evaluate(f"{fn}(i)", {"i": x})] == []


def _retry_template(endpoint_id, query=(), body=None):
    out = {"routed_tool": "treg." + endpoint_id.split(".", 1)[1], "endpoint_id": endpoint_id, "result_state": "empty"}
    mcp._call_routed_guidance(out, httpx.Response(200), catalog_store.load(), list(query), body, max_cost_usd=None)
    return json.loads(out["call_template"])["params"] if "call_template" in out else None


def test_a_direct_industry_search_can_still_be_retried_through_the_route():
    assert _retry_template("leadocean.companies.search", [("industry", "Education"), ("limit", "3")]) == {
        "industry": "Education", "limit": 3}
