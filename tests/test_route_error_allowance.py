"""How far a routed call goes on after provider failures: the error allowance, a continued page's
second ask, and what the call event says about candidates its cost ceiling left unasked."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from treg import call_events as sink
from treg.application.call import route as call_route
from treg.application.call import service
from treg.config import get_settings

from test_call_events import SECRET
from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_failed_dependency import _no_holds
from test_route_people_search_guards import _page, _qe, lists_on  # noqa: F401
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401

DOWN = (503, {"error": "down"})
PERSON = {"full_name": "Patrick Collison", "domain": "stripe.com"}
ASK = {"title": "VP Sales", "limit": 3}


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


async def _second_page(clients, monkeypatch, answers, seen, relay=None):
    fake = _relay_by_provider({"quickenrich": [(200, _qe(3, "QE-2")), *answers], "*": []}, seen)
    monkeypatch.setattr(service, "relay", relay(fake) if relay else fake)
    cursor = (await _page(clients, ASK, "quickenrich"))["output"]["next_cursor"]
    return await clients.post("/call/treg.people.search", json={**ASK, "cursor": cursor})


async def test_a_failed_page_is_asked_once_more_of_the_same_provider(clients, lists_on, monkeypatch):
    seen = []
    r = await _second_page(clients, monkeypatch, [DOWN, (200, _qe(3, None))], seen)
    assert r.status_code == 200, r.text
    assert [s[0] for s in seen] == ["quickenrich"] * 3 and [s[3].get("cursor") for s in seen[1:]] == ["QE-2"] * 2
    assert [t["outcome"] for t in r.json()["_treg"]["tried"]] == ["error", "hit"]
    await _no_holds()


async def test_a_page_that_timed_out_is_asked_once_more(clients, lists_on, monkeypatch):
    monkeypatch.setattr(call_route, "_child_timeout_s", lambda cand: 0.5)
    seen = []

    def slow_second(fake):
        async def relay(*args, **kwargs):
            if len(seen) == 1:
                seen.append(("timed out",))
                await asyncio.sleep(30)
            return await fake(*args, **kwargs)
        return relay

    r = await _second_page(clients, monkeypatch, [(200, _qe(3, None))], seen, slow_second)
    assert r.status_code == 200, r.text
    assert [(t["outcome"], t["status"]) for t in r.json()["_treg"]["tried"]] == [("error", 504), ("hit", 200)]
    await _no_holds()


@pytest.mark.parametrize("answer,asks,status", [
    (DOWN, 2, 502), ((429, {"error": "slow down"}, {"Retry-After": "7"}), 1, 429), ((422, {"error": "bad cursor"}), 1, 422),
    ((401, {"error": "bad key"}), 1, None)])
async def test_a_page_is_asked_at_most_twice_and_never_after_a_rate_limit_or_a_refusal(
        clients, lists_on, monkeypatch, answer, asks, status):
    seen = []
    r = await _second_page(clients, monkeypatch, [answer] * 3, seen)
    assert r.status_code == status or (status is None and r.status_code >= 400), r.text
    assert len(seen) == 1 + asks
    await _no_holds()


@pytest.mark.parametrize("mode,verdict,asks", [("on", "probe", 1), ("observe", "failing", 2)])
async def test_a_page_whose_provider_is_failing_is_asked_only_the_once_its_probe_allows(
        clients, lists_on, monkeypatch, mode, verdict, asks):
    monkeypatch.setattr(call_route.route_health, "mode", lambda: mode)
    guard = call_route._apply_health

    async def probing(*args, **kwargs):
        verdicts = await guard(*args, **kwargs)
        return {**(verdicts or {}), "quickenrich.people.search": verdict}

    monkeypatch.setattr(call_route, "_apply_health", probing)
    seen = []
    r = await _second_page(clients, monkeypatch, [DOWN] * 3, seen)
    assert r.status_code == 502 and len(seen) == 1 + asks, r.text


async def test_a_page_refused_before_its_body_broke_off_is_not_asked_again(clients, lists_on, monkeypatch):
    seen = []

    def broken_refusal(fake):
        async def relay(*args, **kwargs):
            response = await fake(*args, **kwargs)
            if response.status != 422:
                return response

            async def cut():
                yield b"{"
                raise httpx.ReadError("connection lost")
            return replace(response, body_stream=cut())
        return relay

    r = await _second_page(clients, monkeypatch, [(422, {"error": "bad cursor"})] * 2, seen, broken_refusal)
    assert r.status_code >= 400 and len(seen) == 2, r.text
    await _no_holds()


async def test_the_call_event_names_what_the_cost_ceiling_left_unasked(clients, enrichment_on, monkeypatch):
    monkeypatch.setenv("TREG_CALL_EVENTS_URL", "https://stream.example.invalid")
    monkeypatch.setenv("TREG_CALL_EVENTS_HMAC_SECRET", SECRET)
    get_settings.cache_clear()
    sink.reset()
    sent: list[dict] = []

    async def capture(batch, **_):
        sent.extend(json.loads(b"[" + b",".join(batch) + b"]"))

    monkeypatch.setattr(sink, "_post", capture)
    monkeypatch.setattr(service, "relay", _relay_by_provider({"*": [DOWN] * 10}, []))
    capped = await clients.post(f"/call/{ROUTED}", json=PERSON, headers={"X-Treg-Route-Max-Cost": "0.012"})
    await clients.post(f"/call/{ROUTED}", json=PERSON)
    refused = await clients.post(f"/call/{ROUTED}", json=PERSON, headers={"X-Treg-Route-Max-Cost": "0.000001"})
    await sink.drain()
    sink.reset()
    metas = [e["input_meta"] for e in sent if e["endpoint_id"] == ROUTED and not e.get("parent_ref")]
    skipped = [t["endpoint_id"] for t in capped.json()["detail"]["tried"] if t["outcome"] == "skipped"]
    assert skipped and metas[0]["route_cost_skipped"].split(",") == skipped
    assert metas[0]["route_max_cost_micro"] == "12000"
    assert "route_cost_skipped" not in metas[1] and "route_max_cost_micro" not in metas[1]
    assert refused.status_code == 402 and refused.json()["detail"]["error"] == "route_max_cost"
    assert set(skipped) < set(metas[2]["route_cost_skipped"].split(",")) and metas[2]["route_max_cost_micro"] == "1"
