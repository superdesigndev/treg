"""A routed child's 424 Failed Dependency: what the provider depends on failed, so the next
candidate is asked as after a 5xx, and the answer is not held against the provider."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

from sqlmodel import select

from treg.application.call import route as call_route
from treg.application.call import route_health
from treg.application.call import service as call_service
from treg.domain.capacity import signatures as capacity_signatures
from treg.domain.catalog import stats as endpoint_stats
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import health as health_rules
from treg.infra.db import session_maker
from treg.models import Hold

from test_endpoint_stats import _observed, _record
from test_marketplace_call import EP as DIRECT, _balance, platform_on  # noqa: F401
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401

FAILED = (424, {"error": "failed_dependency", "message": "the target answered 503"})
FOUND = (200, {"data": {"email": "p@stripe.com", "score": 90, "verification": {"status": "valid"}}})
PERSON = {"full_name": "Patrick Collison", "domain": "stripe.com"}
VERIFY = "treg.people.email.verify"
LEADMAGIC = "leadmagic.people.email.verify"


async def _no_holds():
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []


def _child(endpoint_id: str = "tomba.people.email.find"):
    cat = catalog_store.load()
    return cat.by_id[endpoint_id], cat.contracts["people.email.find"], cat.adapters[endpoint_id]


def test_a_424_is_an_error_unless_the_row_declares_it():
    ep, contract, adapter = _child()
    raw = json.dumps(FAILED[1]).encode()
    for tier in ("platform", "credential"):
        assert call_route.child_outcome(ep, contract, adapter, 424, raw, tier=tier).kind == "error"
    assert call_route.child_outcome(ep, contract, adapter, 422, raw, tier="platform").kind == "rejected"
    declared_miss = {**ep, "miss": {"status": [424], "means": "no result"}}
    assert call_route.child_outcome(declared_miss, contract, adapter, 424, raw, tier="platform").kind == "declared_miss"
    declared_gone = {**ep, "not_found": {"status": [424], "means": "the target does not exist"}}
    assert call_route.child_outcome(declared_gone, contract, adapter, 424, raw, tier="platform").kind == "not_found"


def test_a_424_is_no_capacity_signal_no_health_failure_and_no_reliability_evidence():
    assert capacity_signatures.classify("tomba", 424, body=json.dumps(FAILED[1]).encode()) is None
    assert not health_rules.failed_status(424)
    assert endpoint_stats.decided(424, None, None, False) == (False, False)
    assert endpoint_stats.decided(424, None, None, True) == (False, False)


async def test_424s_leave_the_published_success_rate_alone(clients):
    for _ in range(6):
        await _record(LEADMAGIC, 200)
    for _ in range(6):
        await _record(LEADMAGIC, 424)
    got = (await _observed([LEADMAGIC]))[LEADMAGIC]
    assert got["samples"] == 12 and got["ok_rate"] == 1.0


async def test_a_424_sends_the_call_to_the_next_provider_whatever_it_bills(clients, enrichment_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_route, "_free_on_failure", lambda cand: False)
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tomba": [FAILED], "hunter": [FOUND]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}", json=PERSON, headers={"X-Treg-Route-Exclude": "findymail"})
    assert r.status_code == 200, r.text
    doc = r.json()["_treg"]
    assert doc["served_by"] == "hunter.people.email.find" and r.json()["output"]["email"] == "p@stripe.com"
    failed, served = doc["tried"]
    assert (failed["provider"], failed["outcome"], failed["status"], failed["charged_micro"]) == ("tomba", "error", 424, 0)
    assert served["outcome"] == "hit" and served["charged_micro"] > 0
    assert before - await _balance(clients) == doc["charged_micro"] == served["charged_micro"]
    await _no_holds()


async def test_424_from_every_provider_is_route_failed_within_the_error_bound(clients, enrichment_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [FAILED] * 10}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}", json=PERSON)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "route_failed" and detail["charged_micro"] == 0
    assert "provider_response" not in detail
    assert len(seen) == 1 + call_route.MAX_ERROR_FALLBACKS
    assert [(t["outcome"], t["status"]) for t in detail["tried"]] == [("error", 424)] * len(seen)
    assert await _balance(clients) == before
    await _no_holds()


async def test_a_424_is_not_retried_on_a_contract_that_is_not_idempotent(clients, enrichment_on, monkeypatch):
    seen = []
    contracts = catalog_store.load().contracts
    monkeypatch.setitem(contracts, "people.email.find", replace(contracts["people.email.find"], idempotent=False))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [FAILED] * 10}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}", json=PERSON)
    assert r.status_code == 502 and r.json()["detail"]["error"] == "route_failed", r.text
    assert len(seen) == 1
    assert await _balance(clients) == before
    await _no_holds()


async def test_a_424_never_takes_the_call_past_the_cost_ceiling(clients, enrichment_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tomba": [FAILED], "hunter": [FAILED], "findymail": [FOUND], "*": [FOUND] * 10}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}", json=PERSON, headers={
        "X-Treg-Route-Max-Cost": "0.03", "X-Treg-Route-Exclude": "leadsforge,leadmagic"})
    assert r.status_code == 502 and r.json()["detail"]["error"] == "route_failed", r.text
    assert [provider for provider, *_ in seen] == ["tomba", "hunter"]
    outcomes = [t["outcome"] for t in r.json()["detail"]["tried"]]
    assert outcomes[:2] == ["error", "error"] and set(outcomes[2:]) == {"skipped"}
    assert await _balance(clients) == before
    await _no_holds()


async def test_a_424_does_not_count_against_the_childs_health(clients, enrichment_on, monkeypatch):
    miss = (200, {"data": {"email": {"status": None, "score": None}}})
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"leadmagic": [FAILED], "tomba": [miss]}, []))
    r = await clients.post(f"/call/{VERIFY}", json={"email": "a@example.com"},
                           headers={"X-Treg-Route-Prefer": "leadmagic,tomba", "X-Treg-Route-Exclude": "hunter"})
    assert r.status_code == 200, r.text
    first = r.json()["_treg"]["tried"][0]
    assert (first["provider"], first["outcome"], first["status"]) == ("leadmagic", "error", 424)
    await asyncio.sleep(0)
    route_health.reset()
    tally = (await route_health.read([LEADMAGIC]))[LEADMAGIC]
    assert (tally.calls, tally.failed) == (1, 0)
    await _no_holds()


async def test_a_direct_call_relays_the_424_as_received(clients, platform_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [FAILED]}, []))
    before = await _balance(clients)
    r = await clients.get(f"/call/{DIRECT}?aweme_id=7")
    assert r.status_code == 424 and r.content == json.dumps(FAILED[1]).encode(), r.text
    assert await _balance(clients) == before
    await _no_holds()
