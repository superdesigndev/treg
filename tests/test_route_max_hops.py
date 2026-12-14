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
