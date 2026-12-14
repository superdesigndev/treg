"""A rule's `max_hops` against the walk's other paths: overflow, a request that never got a
connection, quality ordering over a team's own key, a provider account out of money, a provider
4xx, and a later answer at a provider already asked."""
from __future__ import annotations

import json

import httpx
import pytest

import conftest
from test_capacity_overflow import O, _exhausted, _orthogonal, _route, overflow_on  # noqa: F401
from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_quality_upgrade import ENRICH, HARVEST_FIRST, LINKEDIN, _Reader, _rated, enrich_on  # noqa: F401
from test_route_rules import ROUTED, _flushed, _rule, envelope, events_on, published  # noqa: F401
from test_routing import _example, _person, _relay_by_provider, enrichment_on, people_search_on  # noqa: F401
from treg.application.call import route, service
from treg.config import get_settings

FIND = f"/call/{ROUTED}"
PERSON = {"full_name": "Jean Dupont", "domain": "acme.fr"}
HIT = {"data": {"email": "j.dupont@acme.fr", "score": 99, "verification": {"status": "valid"}}}


async def test_overflow_only_miss_consumes_one_hop(clients, overflow_on, enrichment_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["tomba", "hunter"], max_hops=1)]))
    await _route(endpoint_id="tomba.people.email.find", provider="tomba", method="GET", path="/v1/email-finder")
    await _exhausted("tomba")
    via_aggregator, direct = [], []
    miss = {"success": True, "data": {"data": {"email": None, "score": 0}}, "priceCents": 0.3}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, miss)], via_aggregator))
    monkeypatch.setattr(service, "relay", _relay_by_provider({"hunter": [(200, HIT)]}, direct))
    before = await _balance(clients)
    r = await clients.post(FIND, json=PERSON)
    spent = before - await _balance(clients)
    assert r.status_code == 200 and len(via_aggregator) == 1
    meta = r.json()["_treg"]
    assert not direct, (meta["tried"], spent)
    assert meta["outcome"] == "miss" and meta["stopped_at_max_hops"] == 1
    assert spent == meta["charged_micro"] == 3000


@pytest.mark.parametrize("error", [httpx.PoolTimeout, httpx.ConnectError])
async def test_unwritten_request_preserves_the_first_hop(clients, enrichment_on, monkeypatch, published, error):
    await published(envelope(version=2, rules=[_rule(order=["tomba", "hunter"], max_hops=1)]))
    hosts = []

    async def send(request, **kwargs):
        hosts.append(request.url.host)
        if "tomba" in request.url.host:
            raise error("failed before writing headers", request=request)
        return httpx.Response(200, headers={"Content-Type": "application/json"},
                              stream=httpx.ByteStream(json.dumps(HIT).encode()), request=request)

    monkeypatch.setattr(conftest.app.state.http, "send", send)
    r = await clients.post(FIND, json=PERSON)
    assert len(hosts) == 2 and r.status_code == 200, (hosts, r.status_code)
    assert r.json()["_treg"]["provider"] == "hunter"


async def test_quality_keeps_the_teams_key_first(clients, enrich_on, monkeypatch, published):
    assert (await clients.post("/secrets", json={"name": "blitzapi", "value": "TEST-BLITZ"})).is_success
    rule = _rule(capability="people.enrich", match={"input_type": "linkedin_url"}, order=["blitzapi"], max_hops=1)
    await published(envelope(version=2, rules=[rule]))
    monkeypatch.setattr(route, "_route_quality_reader", _Reader(HARVEST_FIRST))
    seen = []
    answers = {"blitz": [(200, _example("blitzapi.people.enrich"))], "harvest": [(200, {})]}
    monkeypatch.setattr(service, "relay", _relay_by_provider(answers, seen))
    r = await clients.post(ENRICH, json=LINKEDIN, headers={"X-Treg-Route-Quality": "1"})
    meta = r.json()["_treg"]
    assert [s[0] for s in seen] == ["blitz"], (meta["tried"], meta["charged_micro"])
    assert meta["outcome"] == "hit" and meta["tier"] == "credential" and meta["charged_micro"] == 0


async def test_account_exhaustion_is_not_a_caller_cost_limit(clients, enrichment_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic", "tomba"], max_hops=1)]))
    answers = {"leadmagic": [(402, {"error": "insufficient_credits"})], "tomba": [(200, HIT)]}
    monkeypatch.setattr(service, "relay", _relay_by_provider(answers, []))
    r = await clients.post(FIND, json=PERSON)
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (502, "route_failed")
    assert detail["stopped_at_max_hops"] == 1 and detail["charged_micro"] == 0


async def test_rejection_keeps_caller_fault_when_no_retry_is_allowed(clients, enrichment_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic", "tomba"], max_hops=1)]))
    monkeypatch.setattr(service, "relay", _relay_by_provider({"leadmagic": [(400, {"error": "bad"})]}, []))
    r = await clients.post(FIND, json=PERSON)
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "route_caller_fault")


async def test_later_hit_at_same_provider_ends_the_walk(clients, enrichment_on, monkeypatch, events_on, published):
    await published(envelope(version=2, rules=[_rule(order=["tomba", "hunter"], max_hops=1)]))
    ratings = _rated({"tomba.people.email.find": (0.98, 0.99), "hunter.people.email.find": (0.9, 0.9),
                      "tomba.people.email.find.linkedin": (0.8, 0.8)}, "all")
    monkeypatch.setattr(route, "_route_quality_reader", _Reader(ratings))
    monkeypatch.setattr(service, "relay", _relay_by_provider({"tomba": [(200, {}), (200, HIT)]}, []))
    body = {**PERSON, "linkedin_url": "https://www.linkedin.com/in/jeandupont"}
    r = await clients.post(FIND, json=body, headers={"X-Treg-Route-Quality": "1"})
    meta = r.json()["_treg"]
    event = next(e for e in await _flushed(events_on) if e["call_ref"] == r.headers["x-treg-call-id"])
    assert [t["provider"] for t in meta["tried"]] == ["tomba", "tomba"]
    assert meta["outcome"] == "hit"
    assert (meta.get("stopped_at_max_hops"), event["input_meta"].get("route_stop")) == (None, None)


@pytest.mark.parametrize("cap,rows,stopped", [(1, 2, 1), (2, 5, None)])
async def test_search_keeps_partial_rows_or_stops_at_limit(clients, people_search_on, monkeypatch, published,
                                                         cap, rows, stopped):
    rule = _rule(capability="people.search", match={"input_type": "q"}, order=["exa", "parallel"], max_hops=cap)
    await published(envelope(version=2, rules=[rule]))
    answers = {"exa": [(200, {"results": [_person(0), _person(1)]})],
               "parallel": [(200, {"entities": [_person(i) for i in (1, 2, 3, 4)]})]}
    monkeypatch.setattr(service, "relay", _relay_by_provider(answers, []))
    r = await clients.post("/call/treg.people.search", json={"q": "head of tax in phoenix", "limit": 5})
    assert len(r.json()["output"]["people"]) == rows
    assert r.json()["_treg"].get("stopped_at_max_hops") == stopped


@pytest.mark.parametrize("status,body,answered", [
    (403, {"success": False, "error": "Upstream returned status 403",
           "data": {"message": "No access to endpoint"}, "priceCents": 0}, True),
    (402, {"success": False, "error": "Upstream returned status 402",
           "data": {"detail": "Insufficient balance"}, "priceCents": 0}, True),
    (403, {"success": False, "error": "Aggregator denied the request"}, False),
    (402, {"success": False, "error": "Insufficient aggregator balance"}, False),
], ids=["vendor-refusal", "vendor-dry", "aggregator-refusal", "aggregator-dry"])
async def test_only_a_relayed_vendor_answer_consumes_a_hop(
        clients, overflow_on, enrichment_on, monkeypatch, published, status, body, answered):
    await published(envelope(version=2, rules=[_rule(order=["tomba", "hunter"], max_hops=1)]))
    await _route(endpoint_id="tomba.people.email.find", provider="tomba", method="GET", path="/v1/email-finder")
    await _exhausted("tomba")
    via, direct = [], []
    monkeypatch.setattr(O, "_send", _orthogonal([(status, body)], via))
    monkeypatch.setattr(service, "relay", _relay_by_provider({"hunter": [(200, HIT)]}, direct))
    before = await _balance(clients)
    r = await clients.post(FIND, json=PERSON)
    spent = before - await _balance(clients)
    assert len(via) == 1
    if answered:
        assert ([s[0] for s in direct], spent) == ([], 0)
        assert r.status_code == 502 and r.json()["detail"]["error"] == "route_failed"
        assert r.json()["detail"]["stopped_at_max_hops"] == 1
    else:
        assert [s[0] for s in direct] == ["hunter"]
        assert r.status_code == 200 and r.json()["_treg"]["outcome"] == "hit"


@pytest.mark.parametrize("order", [["blitzapi", "harvestapi"], ["harvestapi", "blitzapi"]])
async def test_rejection_considers_the_queue_in_quality_order(clients, enrich_on, monkeypatch, published, order):
    rule = _rule(capability="people.enrich", match={"input_type": "linkedin_url"}, order=order, max_hops=2)
    await published(envelope(version=2, rules=[rule]))
    monkeypatch.setattr(route, "_route_quality_reader", _Reader(HARVEST_FIRST))
    answers = {"harvest": [(400, {"error": "bad request"})], "blitz": [(200, _example("blitzapi.people.enrich"))]}
    seen = []
    monkeypatch.setattr(service, "relay", _relay_by_provider(answers, seen))
    r = await clients.post(ENRICH, json=LINKEDIN, headers={"X-Treg-Route-Quality": "1"})
    assert [s[0] for s in seen] == ["harvest", "blitz"], r.status_code
    assert r.status_code == 200 and r.json()["_treg"]["provider"] == "blitzapi"


async def test_out_of_credits_is_not_a_cost_limit_when_the_last_candidate_was_asked(
        clients, enrichment_on, monkeypatch, published):
    await published(envelope(version=2, rules=[_rule(order=["leadmagic"], max_hops=1)]))
    seen = []
    monkeypatch.setattr(service, "relay", _relay_by_provider(
        {"leadmagic": [(402, {"error": "insufficient_credits"})]}, seen))
    r = await clients.post(FIND, json=PERSON, headers={
        "X-Treg-Route-Exclude": "hunter,tomba,leadsforge,findymail,aviato,fiber-ai"})
    assert [s[0] for s in seen] == ["leadmagic"]
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (502, "route_failed")
    assert "stopped_at_max_hops" not in detail


@pytest.mark.parametrize("cap", [None, 1])
async def test_quality_keeps_anonymous_ahead_of_paid(clients, enrichment_on, monkeypatch, published, cap):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "greenhouse,theirstack")
    monkeypatch.setenv("TREG_PLATFORM_KEY_THEIRSTACK", "TEST-THEIRSTACK")
    get_settings.cache_clear()
    extra = {"max_hops": cap} if cap is not None else {}
    rule = _rule(capability="companies.jobs", match={"tld": "com"}, order=["theirstack"], **extra)
    await published(envelope(version=2, rules=[rule]))
    ratings = _rated({"theirstack.jobs.search": (0.99, 0.99)}, "all")
    monkeypatch.setattr(route, "_route_quality_reader", _Reader(ratings))
    seen = []
    answers = {"greenhouse": [(200, {"jobs": [{"title": "Greenhouse Job"}]})],
               "theirstack": [(200, {"data": [{"job_title": "TheirStack Job"}]})]}
    monkeypatch.setattr(service, "relay", _relay_by_provider(answers, seen))
    body = {"ats": "greenhouse", "board": "discord", "domain": "discord.com", "limit": 2}
    r = await clients.post("/call/treg.companies.jobs", json=body, headers={"X-Treg-Route-Quality": "1"})
    assert ([s[0] for s in seen], r.json()["_treg"]["charged_micro"]) == (["greenhouse"], 0)
