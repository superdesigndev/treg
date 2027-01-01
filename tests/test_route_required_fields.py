"""`required_fields` in the body of `treg.people.enrich`.

Opt-in: the output fields the caller cannot do without. A provider that cannot map one is not asked;
an answer missing one does not end the route, which asks at most two more providers and then returns
the answer with the most of them, naming what is missing. Without the key nothing changes."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from treg import mcp
from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.catalog.routing.contracts import parse_contracts

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_quality_upgrade import ENRICH, LINKEDIN, enrich_on  # noqa: F401
from test_route_rules import _flushed, events_on  # noqa: F401
from test_routing import _example, _relay_by_provider


def _blitz(**person) -> dict:
    """BlitzAPI's captured answer with some of the person's own fields changed."""
    doc = copy.deepcopy(_example("blitzapi.people.enrich"))
    doc["person"].update(person)
    return doc


NO_TITLE = _blitz(experiences=[], headline=None)
HARVEST = _example("harvestapi.linkedin.user.profile")
HARVEST_NO_TITLE = copy.deepcopy(HARVEST)
for _role in (*HARVEST_NO_TITLE["element"]["experience"], *HARVEST_NO_TITLE["element"]["currentPosition"]):
    _role["position"] = None


async def test_without_it_the_first_answer_ends_the_route(clients, enrich_on, monkeypatch):
    for extra in ({}, {"required_fields": None}, {"required_fields": []}):
        seen = []
        monkeypatch.setattr(call_service, "relay", _relay_by_provider({"blitz": [(200, NO_TITLE)]}, seen))
        r = await clients.post(ENRICH, json={**LINKEDIN, **extra})
        assert r.status_code == 200, r.text
        assert [s[0] for s in seen] == ["blitz"] and "missing_fields" not in r.json()["_treg"]


async def test_an_answer_with_the_field_ends_the_route(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, _example("blitzapi.people.enrich"))]}, seen))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["last_name"]})
    assert r.status_code == 200, r.text
    assert [s[0] for s in seen] == ["blitz"]
    assert r.json()["_treg"]["outcome"] == "hit" and r.json()["_treg"]["missing_fields"] == []


async def test_an_answer_missing_the_field_asks_the_next_provider_and_both_are_billed(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, NO_TITLE)], "harvest": [(200, HARVEST)]}, seen))
    before = await _balance(clients)
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title"]})
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert [s[0] for s in seen] == ["blitz", "harvest"]
    assert meta["served_by"] == "harvestapi.linkedin.user.profile" and r.json()["output"]["title"]
    assert [(t["outcome"], t.get("detail", "")) for t in meta["tried"]] == [("weak", "thin answer: no title"), ("hit", "")]
    assert meta["missing_fields"] == []
    assert meta["charged_micro"] == sum(t["charged_micro"] for t in meta["tried"]) == before - await _balance(clients)
    assert all(t["charged_micro"] > 0 for t in meta["tried"])


async def test_it_reaches_no_provider(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, _example("blitzapi.people.enrich"))]}, seen))
    await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["last_name"]})
    assert "required_fields" not in str(seen)


async def test_the_answer_with_most_of_them_comes_back_named_incomplete(clients, enrich_on, monkeypatch, events_on):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, NO_TITLE)], "harvest": [(200, {})]}, []))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title", "last_name", "title"]})
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert meta["served_by"] == "blitzapi.people.enrich" and meta["outcome"] == "weak"
    assert meta["missing_fields"] == ["title"]
    event = next(e for e in await _flushed(events_on) if e["call_ref"] == r.headers["x-treg-call-id"])
    assert event["input_meta"]["route_required_fields"] == "title,last_name"
    assert event["input_meta"]["route_missing_fields"] == "title"


async def test_a_provider_that_cannot_return_the_field_is_not_asked(clients, enrich_on, monkeypatch):
    seen = []
    no_company = _blitz(experiences=[])
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"blitz": [(200, no_company)]}, seen))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["company_domain"]})
    assert r.status_code == 200, r.text
    assert "harvest" not in [s[0] for s in seen]
    assert {"endpoint_id": "harvestapi.linkedin.user.profile", "why": "cannot return company_domain"} in r.json()["_treg"]["dropped"]


async def test_nobody_who_can_return_it_is_a_free_refusal(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({}, seen))
    before = await _balance(clients)
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["company_domain"]},
                           headers={"X-Treg-Route-Exclude": "blitzapi"})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "no_route_candidate", r.text
    assert not seen and await _balance(clients) == before


def test_the_refusal_names_the_fields_when_only_they_ruled_everyone_out():
    ep = store.load().by_id["treg.people.enrich"]
    options = call_route.RouteOptions(required_fields=("company_domain",))
    plan = SimpleNamespace(variant=("linkedin_url",), dropped=[
        {"endpoint_id": "harvestapi.linkedin.user.profile", "why": "cannot return company_domain"}])
    refusal = call_route._no_candidate_refusal(ep, plan, options)
    assert refusal.status_code == 422 and "required_fields (company_domain)" in refusal.detail["message"]
    assert mcp._routed_recovery_hint(ep, refusal.detail, None, {}) == (
        "body", "No provider returns every field in `params.required_fields`. Name fewer.")


async def test_with_the_waterfall_off_the_first_answer_comes_back_with_what_it_lacks(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"blitz": [(200, NO_TITLE)]}, seen))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title"]},
                           headers={"X-Treg-Route-Waterfall": "0"})
    assert len(seen) == 1 and r.json()["_treg"]["missing_fields"] == ["title"]


async def test_the_cost_ceiling_still_holds(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"blitz": [(200, NO_TITLE)]}, seen))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title"]},
                           headers={"X-Treg-Route-Max-Cost": "0.001"})
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert len(seen) == 1 and meta["capped"] is True and meta["missing_fields"] == ["title"]
    assert meta["charged_micro"] <= 1000


@pytest.mark.parametrize("value", ["title", ["email"], ["title", 3], [["title"]], [{"a": 1}], {"title": True}])
async def test_an_unknown_field_is_refused_uncharged(clients, enrich_on, monkeypatch, value):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({}, seen))
    before = await _balance(clients)
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": value})
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (422, "route_required_fields_unsupported"), r.text
    assert "a list of any of: title, company, company_domain" in detail["message"]
    assert not seen and await _balance(clients) == before


async def test_another_tool_refuses_it_rather_than_ignore_it(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({}, seen))
    r = await clients.post("/call/treg.companies.enrich", json={"domain": "stripe.com", "required_fields": ["industry"]})
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (422, "route_required_fields_unsupported")
    assert "treg.people.enrich" in detail["message"] and not seen
    kind, hint = mcp._routed_recovery_hint(store.load().by_id["treg.companies.enrich"], detail, None, {})
    assert kind == "body" and hint.startswith("Correct `params.required_fields`")


async def test_the_catalog_names_the_fields(clients, enrich_on):
    ep = (await clients.get("/catalog/endpoints/treg.people.enrich")).json()["endpoint"]
    spec = ep["input"]["body"]["required_fields"]
    assert spec["items"]["enum"] == list(store.load().contracts["people.enrich"].required_fields)
    assert spec["required"] is False and "own price" in spec["note"]
    other = (await clients.get("/catalog/endpoints/treg.companies.enrich")).json()["endpoint"]
    assert "required_fields" not in other["input"]["body"]


async def test_at_most_two_more_providers_are_asked(clients, enrich_on, monkeypatch):
    names = ("BLITZAPI", "HARVESTAPI", "ICYPEAS", "PROSPEO", "LEADMAGIC", "AVIATO")
    for p in names:
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", ",".join(names).lower())
    get_settings.cache_clear()
    not_found, broken = (404, {"error": "not found"}), (500, {"error": "down"})
    for second, third in [((200, {}), (200, {})), ((200, HARVEST_NO_TITLE), (200, {})), ((200, {}), not_found),
                          ((200, {}), broken), (broken, not_found)]:
        seen = []
        answers = {"blitz": [(200, NO_TITLE)], "harvest": [second], "leadmagic": [third] * 3, "aviato": [third] * 3,
                   "icypeas": [third] * 3, "prospeo": [third] * 3}
        monkeypatch.setattr(call_service, "relay", _relay_by_provider(answers, seen))
        r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title", "company"]},
                               headers={"X-Treg-Route-Prefer": "blitzapi,harvestapi"})
        assert r.status_code == 200, r.text
        meta = r.json()["_treg"]
        assert len(meta["tried"]) == 3, meta["tried"]
        assert meta["served_by"] == ("harvestapi.linkedin.user.profile" if second[1] is HARVEST_NO_TITLE
                                     else "blitzapi.people.enrich"), "the fuller answer"


def test_a_contract_offers_only_its_own_output_fields():
    contract = {"identity": [{"email": "string"}], "output": {"name": {"type": "string"}}, "miss": "name == null"}
    assert parse_contracts({"contracts": {"x.y": {**contract, "required_fields": ["name"]}}})["x.y"].required_fields == ("name",)
    with pytest.raises(ValueError, match="required_fields names fields outside its output: size"):
        parse_contracts({"contracts": {"x.y": {**contract, "required_fields": ["size"]}}})


async def test_min_results_does_not_hide_the_better_answer(clients, enrich_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, NO_TITLE)], "harvest": [(200, HARVEST)]}, []))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title"]},
                           headers={"X-Treg-Route-Min-Results": "2"})
    assert r.json()["_treg"]["served_by"] == "harvestapi.linkedin.user.profile", r.text
    assert r.json()["_treg"]["missing_fields"] == []


@pytest.mark.parametrize("waterfall", ["1", "0"])
async def test_a_miss_lacks_every_field(clients, enrich_on, monkeypatch, events_on, waterfall):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, {"found": False, "person": None})], "harvest": [(200, {})]}, []))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title", "company"]},
                           headers={"X-Treg-Route-Waterfall": waterfall})
    assert r.status_code == 200 and r.json()["_treg"]["outcome"] == "miss", r.text
    assert r.json()["_treg"]["missing_fields"] == ["title", "company"]
    event = next(e for e in await _flushed(events_on) if e["call_ref"] == r.headers["x-treg-call-id"])
    assert event["input_meta"]["route_missing_fields"] == "title,company"


async def test_an_upgrade_that_joins_two_answers_is_refused(clients, enrich_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({}, seen))
    r = await clients.post(ENRICH, json={"email": "alex@example.com", "required_fields": ["title"]},
                           headers={"X-Treg-Route-Upgrade": "linkedin_url"})
    assert r.status_code == 422 and "drop one" in r.json()["detail"]["message"] and not seen


@pytest.mark.parametrize("empty", [None, []])
async def test_an_empty_list_changes_nothing_on_another_tool(clients, enrich_on, monkeypatch, empty):
    r = await clients.post("/call/treg.companies.enrich", json={"domain": "stripe.com", "required_fields": empty})
    assert "required_fields" not in r.text


async def test_the_required_fields_outweigh_the_rest_of_the_answer(clients, enrich_on, monkeypatch):
    fewer = copy.deepcopy(HARVEST)
    fewer["element"].update(location=None, linkedinUrl=None)   # as many output fields as NO_TITLE carries
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"blitz": [(200, NO_TITLE)], "harvest": [(200, fewer)]}, []))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title", "company", "location"]})
    assert r.json()["_treg"]["served_by"] == "harvestapi.linkedin.user.profile", r.text
    assert r.json()["_treg"]["missing_fields"] == ["location"]


async def test_min_results_and_complete_never_serve_another_person(clients, enrich_on, monkeypatch):
    other = copy.deepcopy(HARVEST)
    other["element"].update(linkedinUrl="https://www.linkedin.com/in/sam-other", publicIdentifier="sam-other",
                            firstName="Sam", lastName="Other")
    mine = copy.deepcopy(NO_TITLE)
    mine["person"]["linkedin_url"] = LINKEDIN["linkedin_url"]
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"blitz": [(200, mine)], "harvest": [(200, other)]}, []))
    r = await clients.post(ENRICH, json={**LINKEDIN, "required_fields": ["title"]},
                           headers={"X-Treg-Route-Complete": "1", "X-Treg-Route-Min-Results": "2"})
    assert r.json()["output"]["last_name"] == "Example" and r.json()["_treg"]["missing_fields"] == ["title"], r.text


@pytest.mark.parametrize("empty", [None, []])
async def test_an_empty_list_keeps_a_cursor_valid(clients, enrich_on, monkeypatch, empty):
    """The cursor is bound to the question: the option is taken out before it is written and before it is read."""
    read = []
    monkeypatch.setattr(call_route, "_read_cursor", lambda ep, cursor, given: read.append(dict(given)))
    await clients.post("/call/treg.people.search", json={"title": "VP Sales", "required_fields": empty, "cursor": "x"})
    assert read == [{"title": "VP Sales"}]
