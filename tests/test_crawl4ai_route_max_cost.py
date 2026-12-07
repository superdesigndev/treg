"""Max-Cost can refuse a header-settled scrape when the hold is the worst-case ceiling.

A hard-effort page is not deterministic from a fixed public URL, so these tests use a
controlled upstream that returns x-c4-cost, the header that settles the call. Floor and
worst-case figures are injected on a copy of the row so the suite does not pin catalog prices.
"""
from __future__ import annotations

import copy

import pytest

from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store

from test_marketplace_call import _balance
from test_routing import _relay_by_provider


# Controlled figures, not the shipped crawl4ai.web.scrape prices.
FLOOR_CREDITS = "1.00"
FLOOR_MICRO = 1_000
HARD_CREDITS = "8.00"
HARD_MICRO = 8_000
# Above the worst-case hold (and a typical platform margin on it); between the floor and the hold.
ABOVE_HARD = "0.012"
BELOW_HARD = "0.005"

EP = "crawl4ai.web.scrape"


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
def header_settled_worst_case(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_MARGIN", "0")
    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "PLATFORM-C4AI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai")
    get_settings.cache_clear()
    cat = catalog_store.load()
    ep = copy.deepcopy(cat.by_id[EP])
    ep["cost"]["value"] = 1.0
    ep["cost"]["worst_case"] = 8.0
    monkeypatch.setitem(cat.by_id, EP, ep)
    yield
    get_settings.cache_clear()


async def test_max_cost_below_the_hard_effort_hold_refuses_before_the_provider(
    clients, header_settled_worst_case, monkeypatch,
):
    """A ceiling at or above the floor but below the worst-case hold must not admit the child."""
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
        f"/call/{EP}",
        json={"url": "https://example.com", "format": "md"},
        headers={"X-Treg-Route-Max-Cost": BELOW_HARD},
    )
    assert direct.status_code == 402, direct.text
    assert direct.json()["detail"]["error"] == "route_max_cost"
    assert direct.json()["detail"]["estimated_cost_micro"] == HARD_MICRO
    assert seen == []
    assert await _balance(clients) == before


async def test_a_hard_page_under_a_high_enough_ceiling_settles_at_x_c4_cost(
    clients, header_settled_worst_case, monkeypatch,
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
    clients, header_settled_worst_case, monkeypatch,
):
    """Unused worst-case hold goes back; a missing reason to charge the ceiling does not keep it."""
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
