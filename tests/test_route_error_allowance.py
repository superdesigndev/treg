"""How far a routed call goes on after provider failures."""

from types import SimpleNamespace

import pytest

from treg.application.call import route as call_route
from treg.application.call import service

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_failed_dependency import _no_holds
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401

DOWN = (503, {"error": "down"})
PERSON = {"full_name": "Patrick Collison", "domain": "stripe.com"}


@pytest.mark.parametrize("walked_s,asked", [(0, 4), (call_route.ERROR_WALK_S, 3)])
async def test_the_last_error_fallback_is_only_for_a_walk_that_failed_fast(
        clients, enrichment_on, monkeypatch, walked_s, asked):
    seen, clock = [], iter([0.0])
    monkeypatch.setattr(call_route, "time", SimpleNamespace(monotonic=lambda: next(clock, walked_s)))
    monkeypatch.setattr(service, "relay", _relay_by_provider({"*": [DOWN] * 10}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}", json=PERSON)
    assert r.status_code == 502 and r.json()["detail"]["error"] == "route_failed", r.text
    assert len(seen) == len(r.json()["detail"]["tried"]) == asked
    assert await _balance(clients) == before
    await _no_holds()


async def test_three_rejections_end_the_walk_even_after_a_miss(clients, enrichment_on, monkeypatch):
    seen = []
    miss = (200, {"data": {"email": None, "score": None}})
    monkeypatch.setattr(service, "relay", _relay_by_provider({"*": [miss] + [(422, {"error": "bad"})] * 9}, seen))
    r = await clients.post(f"/call/{ROUTED}", json=PERSON)
    assert r.status_code == 200 and r.json()["_treg"]["outcome"] == "miss", r.text
    assert len(seen) == 1 + call_route.MAX_ERROR_FALLBACKS
    await _no_holds()
