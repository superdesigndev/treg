"""crawl4ai.web.scrape holds the documented hard-effort ceiling so Max-Cost can refuse it.

A hard-effort page is not deterministic from a fixed public URL, so these tests use a
controlled upstream that returns x-c4-cost, the header that settles the call.
"""
from __future__ import annotations


import pytest

from treg.application.call import service as call_service
from treg.application.call.resolve import QueryValues, price_call
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store

from test_marketplace_call import _balance
from test_routing import _relay_by_provider


HARD_CREDITS = "3.70"
HARD_MICRO = 3_700
FLOOR_CREDITS = "0.25"
FLOOR_MICRO = 250
# Above the hard-effort hold, and above a typical platform margin on that hold.
ABOVE_HARD = "0.005"
BELOW_HARD = "0.001"


def test_scrape_hold_covers_the_documented_hard_effort_price():
    """The quoted $0.00025 is the floor; the hold is one page at 3.70 credits."""
    ep = catalog_store.load().by_id["crawl4ai.web.scrape"]
    pricing = price_call(
        ep, QueryValues(()), b'{"url":"https://example.com","format":"md"}', set()
    )
    assert pricing.estimate_micro == FLOOR_MICRO
    assert pricing.worst_case_micro == HARD_MICRO
    assert max(pricing.estimate_micro, pricing.worst_case_micro) == HARD_MICRO


def _c4_relay(seen, cost_credits: str, markdown: str = "# Example Domain"):
    """Like the routing helper, but the answer carries the x-c4-cost header settlement reads."""
    base = _relay_by_provider(
        {"crawl4ai": [(200, {"ok": True, "markdown": markdown, "engine": "archive"})]},
        seen,
    )

    async def _relay(request, upstream_url, tool, secrets, client, drop_params=None, force_identity=False):
        response = await base(
            request, upstream_url, tool, secrets, client,
            drop_params=drop_params, force_identity=force_identity,
        )
        return UpstreamResponse(
            response.status,
            response.raw_headers + ((b"x-c4-cost", cost_credits.encode()),),
            response.body_stream, response.close,
        )

    return _relay


@pytest.fixture
def crawl4ai_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_MARGIN", "0")
    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "PLATFORM-C4AI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_max_cost_below_the_hard_effort_hold_refuses_before_the_provider(
    clients, crawl4ai_on, monkeypatch,
):
    """A ceiling at or above the $0.00025 floor but below 3.70 credits must not admit the child."""
    seen = []
    monkeypatch.setattr(call_service, "relay", _c4_relay(seen, HARD_CREDITS))
    before = await _balance(clients)
    routed = await clients.post(
        "/call/treg.web.extract",
        json={"url": "https://example.com"},
        headers={"X-Treg-Route-Max-Cost": BELOW_HARD, "X-Treg-Route-Waterfall": "0"},
    )
    assert routed.status_code == 402, routed.text
    assert routed.json()["detail"]["error"] == "route_max_cost"
    assert seen == []
    assert await _balance(clients) == before

    direct = await clients.post(
        "/call/crawl4ai.web.scrape",
        json={"url": "https://example.com", "format": "md"},
        headers={"X-Treg-Route-Max-Cost": BELOW_HARD},
    )
    assert direct.status_code == 402, direct.text
    assert direct.json()["detail"]["error"] == "route_max_cost"
    assert direct.json()["detail"]["estimated_cost_micro"] == HARD_MICRO
    assert seen == []
    assert await _balance(clients) == before


async def test_a_hard_page_under_a_high_enough_ceiling_settles_at_x_c4_cost(
    clients, crawl4ai_on, monkeypatch,
):
    seen = []
    monkeypatch.setattr(call_service, "relay", _c4_relay(seen, HARD_CREDITS))
    before = await _balance(clients)
    response = await clients.post(
        "/call/treg.web.extract",
        json={"url": "https://example.com"},
        headers={"X-Treg-Route-Max-Cost": ABOVE_HARD, "X-Treg-Route-Waterfall": "0"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["_treg"]["provider"] == "crawl4ai"
    assert int(response.headers["x-treg-cost-micro"]) == HARD_MICRO
    assert before - await _balance(clients) == HARD_MICRO
    assert len(seen) == 1 and seen[0][0] == "crawl4ai"


async def test_a_cheap_page_under_a_high_enough_ceiling_settles_at_the_floor_not_the_hold(
    clients, crawl4ai_on, monkeypatch,
):
    """Unused hard-effort hold goes back; a missing reason to charge 3.70 does not keep it."""
    seen = []
    monkeypatch.setattr(call_service, "relay", _c4_relay(seen, FLOOR_CREDITS))
    before = await _balance(clients)
    response = await clients.post(
        "/call/treg.web.extract",
        json={"url": "https://example.com"},
        headers={"X-Treg-Route-Max-Cost": ABOVE_HARD, "X-Treg-Route-Waterfall": "0"},
    )
    assert response.status_code == 200, response.text
    assert int(response.headers["x-treg-cost-micro"]) == FLOOR_MICRO
    assert before - await _balance(clients) == FLOOR_MICRO
    assert len(seen) == 1
