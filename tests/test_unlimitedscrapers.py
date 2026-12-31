"""Unlimited Scrapers: every tool runs on treg's key and a team's own, the key is checked on the free
usage route, the capacity sweep reads that route's wallet, and an empty wallet reads as out of money."""
import httpx
import pytest
from httpx import AsyncClient

from treg import oauth_providers
from treg.api import app
from treg.domain.capacity import collectors, signatures
from treg.domain.catalog import store


def _rows():
    return [e for e in store.load().endpoints if e.get("provider") == "unlimitedscrapers"]


def test_every_tool_runs_on_treg_key():
    cat = store.load()
    rows = _rows()
    assert rows
    assert [e["id"] for e in rows if not cat.platform_eligible(e)] == []


def test_key_rides_in_the_x_api_key_header():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("unlimitedscrapers"))
    assert [(b["name"], b["format"]) for b in bindings] == [("x-api-key", "{secret}")]


async def test_key_check_refuses_a_bad_key_on_the_free_usage_route(clients, monkeypatch):
    def probe(request):
        assert (request.method, request.url.path, request.url.params.get("days")) == ("GET", "/v1/usage", "1")
        if request.headers.get("x-api-key") != "usk_good":
            return httpx.Response(401, json={"ok": False, "cost_usd": 0, "error": {
                "code": "invalid_api_key", "message": "unknown API key", "retryable": False}})
        return httpx.Response(200, json={"ok": True, "data": {"balance_usd": 1.5, "days": [], "plan": "wallet",
                                                              "total_successes": 0}})

    async with AsyncClient(transport=httpx.MockTransport(probe)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        bad = await clients.post("/connections/token", json={"provider": "unlimitedscrapers", "token": "usk_bad"})
        assert bad.status_code == 422 and "rejected" in bad.text
        good = await clients.post("/connections/token", json={"provider": "unlimitedscrapers", "token": "usk_good"})
        assert good.status_code == 200, good.text


async def test_capacity_reads_the_free_usage_route():
    def probe(request):
        assert str(request.url) == "https://api.unlimitedscrapers.com/v1/usage?days=1"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"ok": True, "data": {"balance_usd": 99.99626, "plan": "wallet"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._unlimitedscrapers(client, "test-key")
    assert row == {"value": 99.99626, "unit": "USD", "note": "prepaid wallet"}


@pytest.mark.parametrize("payload", [
    {"data": {"balance_usd": None}},
    {"data": {"balance_usd": "12"}},
    {"data": {"balance_usd": -1}},
    {"data": None},
    {},
])
async def test_capacity_refuses_a_balance_it_cannot_trust(payload):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=payload)
    )) as client:
        with pytest.raises(ValueError):
            await collectors._unlimitedscrapers(client, "test-key")


def test_an_empty_wallet_is_out_of_money():
    body = b'{"ok":false,"cost_usd":0,"error":{"code":"insufficient_credits","message":"fund the wallet","retryable":false}}'
    assert signatures.classify("unlimitedscrapers", 402, None, body).kind == "balance"
