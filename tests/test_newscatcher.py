"""NewsCatcher's balance collector: the capacity sweep reads the free `/news-api/subscription`
route. Prices and routes are rows in src/treg/catalog/newscatcher.yaml, judged by the validator and
the round-trip test, not restated here."""
from __future__ import annotations

import httpx
import pytest

from treg.config import get_settings, platform_setting_name
from treg.domain.capacity import collectors


async def _balance(monkeypatch, body):
    monkeypatch.setattr(get_settings(), platform_setting_name("newscatcher"), "test")

    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://api.newscatcherapi.com/news-api/subscription"
        assert request.headers["x-api-key"] == "test"
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        return await collectors.provider_balance("newscatcher", client)


async def test_newscatcher_capacity_reads_the_free_subscription_balance(monkeypatch):
    row = await _balance(monkeypatch, {"plan": "free", "credits_balance": 9871.5})
    assert (row["value"], row["unit"]) == (9871.5, "credits")


@pytest.mark.parametrize("balance", [None, True, "100", -1])
async def test_newscatcher_capacity_refuses_a_balance_it_cannot_trust(balance, monkeypatch):
    row = await _balance(monkeypatch, {"plan": "free", "credits_balance": balance})
    assert row["value"] is None and "NewsCatcher returned no valid credit balance" in row["note"], row
