"""A rule's `max_hops` against the walk's other paths: overflow, a request that never got a
connection, quality ordering over a team's own key, a provider account out of money, a provider
4xx, and a later answer at a provider already asked."""
from __future__ import annotations



from test_capacity_overflow import O, _exhausted, _orthogonal, _route, overflow_on  # noqa: F401
from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_quality_upgrade import ENRICH, HARVEST_FIRST, LINKEDIN, _Reader, _rated, enrich_on  # noqa: F401
from test_route_rules import ROUTED, _flushed, _rule, envelope, events_on, published  # noqa: F401
from test_routing import _example, _person, _relay_by_provider, enrichment_on, people_search_on  # noqa: F401
from treg.application.call import route, service

FIND = f"/call/{ROUTED}"
PERSON = {"full_name": "Jean Dupont", "domain": "acme.fr"}
HIT = {"data": {"email": "j.dupont@acme.fr", "score": 99, "verification": {"status": "valid"}}}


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
