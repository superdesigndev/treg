"""What each Crawl4AI, Exa and Apollo row holds and bills, read from the catalog's own rows."""

from __future__ import annotations

import json

import pytest

from treg.application.call import cost
from treg.domain.catalog import store
from treg.domain.money import settlement

CREDIT = {"crawl4ai": 1_000, "apollo": 26_000}   # micro-USD (fx.yaml)


def _bill(endpoint_id: str, doc: object, *, body: dict | None = None, headers: dict | None = None,
          terminal: bool = False) -> tuple[int, int]:
    """(hold, charge) of one call answered 200 with `doc`; `terminal` settles it as a finished job."""
    cat = store.load()
    ep = cat.by_id[endpoint_id]
    request = settlement.request_evidence([], json.dumps(body).encode() if body else b"")
    hold, _, _, terms = cost.price(ep, cat, request)
    basis = cost.basis(cat, ep, hold, terminal=terminal)
    return hold, cost.charge(terms, basis, hold, 200, doc, raw=json.dumps(doc).encode(), headers=headers,
                             request_data=request, terminal=terminal)[1]


@pytest.mark.parametrize("endpoint_id,doc,without_header", [
    ("crawl4ai.web.scrape", {"data": {"text_len": 80, "markdown": "# A page"}}, 380),
    ("crawl4ai.web.scrape", {"data": {"text_len": 0, "markdown": ""}}, 0),
    ("crawl4ai.web.answer", {"data": {"answer": {"text": "42"}}}, 2_150),
    ("crawl4ai.web.answer", {"data": {"answer": {"text": ""}}}, 0),
    ("crawl4ai.companies.enrich", {"data": {"name": "Stripe"}}, 740),
    ("crawl4ai.companies.enrich", {"data": {"name": None}}, 0),
    ("crawl4ai.people.email.find", {"data": {"email": {"value": "a@example.com"}}}, 990),
    ("crawl4ai.people.email.find", {"data": {"email": None}}, 0),
    ("crawl4ai.people.search", {"data": []}, 19_000),
])
def test_crawl4ai_bills_its_header_and_the_row_rule_only_without_one(endpoint_id, doc, without_header):
    assert _bill(endpoint_id, doc, headers={"x-c4-cost": "1.952"})[1] == 1_952
    assert _bill(endpoint_id, doc, headers={"x-c4-cost": "0"})[1] == 0
    assert _bill(endpoint_id, doc)[1] == without_header


@pytest.mark.parametrize("limit,held", [(None, 19_000), (1, 950), (20, 19_000), (100, 95_000)])
def test_crawl4ai_people_search_holds_each_person_asked_for(limit, held):
    assert _bill("crawl4ai.people.search", {}, body={"limit": limit} if limit else {})[0] == held


@pytest.mark.parametrize("doc,charged", [({"added": True}, 1_000_000), ({"added": False}, 0), ({}, 0)])
def test_a_watch_budget_bills_the_credits_bought_whatever_the_header_says(doc, charged):
    assert _bill("crawl4ai.watch.budget.add", doc, body={"credits": 1_000},
                 headers={"x-c4-cost": "0"}) == (1_000_000, charged)


@pytest.mark.parametrize("endpoint_id,body,held", [
    ("exa.web.search", {"numResults": 5, "type": "auto"}, 7_000),
    ("exa.people.search", {"numResults": 6}, 7_000),
    ("exa.people.search", {"numResults": 20}, 20_000),
    ("exa.people.search", {}, 10_000),
    ("exa.web.contents.get", {"urls": ["https://a.example", "https://b.example"]}, 2_000),
    ("exa.instagram.search.users", {}, 7_000),
    ("exa.web.answer", {}, 5_000),
    ("exa.agent.run", {"budget": {"maxCostDollars": 3}}, 3_000_000),
])
def test_exa_bills_the_total_it_reports_and_the_hold_without_one(endpoint_id, body, held):
    terminal = endpoint_id == "exa.agent.run"
    for total, charged in ((0.016, 16_000), (0, 0)):
        assert _bill(endpoint_id, {"costDollars": {"total": total}}, body=body, terminal=terminal) == (held, charged)
    assert _bill(endpoint_id, {"results": []}, body=body, terminal=terminal) == (held, held)


@pytest.mark.parametrize("endpoint_id,doc,credits", [
    ("apollo.companies.enrich", {"organization": {"name": "Apple"}}, 1),
    ("apollo.companies.enrich", {"organization": {"id": "x"}}, 1),
    ("apollo.companies.enrich", {"organization": None}, 0),
    ("apollo.companies.enrich", {}, 0),
    ("apollo.companies.search", {"organizations": [{"name": "Apple"}]}, 1),
    ("apollo.companies.search", {"organizations": []}, 0),
    ("apollo.companies.search", {"organizations": None}, 0),
    ("apollo.companies.search", {"pagination": {}}, 1),
    ("apollo.companies.jobs", {"organization_job_postings": []}, 1),
    ("apollo.people.enrich", {"person": {"id": "x", "match_confidence": "high"}}, 1),
    ("apollo.people.enrich", {"person": {"match_confidence": "none", "email": "a@example.com"}}, 1),
    ("apollo.people.enrich", {"person": {"match_confidence": "none", "email": None}}, 0),
    ("apollo.people.enrich", {"person": {"id": "x", "email": ""}}, 0),
    ("apollo.people.enrich", {"person": None}, 0),
])
def test_apollo_bills_a_credit_for_data_and_nothing_for_a_miss(endpoint_id, doc, credits):
    assert _bill(endpoint_id, doc) == (CREDIT["apollo"], credits * CREDIT["apollo"])


@pytest.mark.parametrize("endpoint_id,doc,credits", [
    ("apollo.people.phone.find", {"webhook_result": {"status": "success", "credits_consumed": 8, "people": []}}, 8),
    ("apollo.people.phone.find", {"webhook_result": {"status": "success", "credits_consumed": 0, "people": []}}, 0),
    ("apollo.people.phone.find", {"webhook_result": {"status": "success", "people": []}}, 9),
    ("apollo.people.phone.validate", {"webhook_result": {"status": "success", "credits_consumed": 20}}, 20),
    ("apollo.people.phone.validate", {"webhook_result": {"status": "success"}}, 8),
])
def test_an_apollo_job_bills_the_credits_its_result_reports(endpoint_id, doc, credits):
    assert _bill(endpoint_id, doc, terminal=True)[1] == credits * CREDIT["apollo"]


@pytest.mark.parametrize("endpoint_id", [
    "apollo.companies.enrich", "apollo.people.enrich", "crawl4ai.web.scrape", "crawl4ai.people.enrich",
    "crawl4ai.people.email.verify", "crawl4ai.linkedin.user.profile", "crawl4ai.linkedin.search.jobs",
])
def test_a_2xx_that_only_names_an_error_is_free(endpoint_id):
    assert _bill(endpoint_id, {"error": {"code": "unavailable"}})[1] == 0
