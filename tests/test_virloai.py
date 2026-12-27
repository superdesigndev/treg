"""Virlo: every tool runs on treg's key and a team's own, the key is checked on the free balance
route, and the capacity sweep reads that route's credits."""
import httpx
import pytest
from httpx import AsyncClient

from treg import oauth_providers
from treg.api import app
from treg.domain.catalog import store
from treg.domain.capacity import collectors


def _rows():
    return [e for e in store.load().endpoints if e.get("provider") == "virloai"]


def test_every_tool_runs_on_treg_key():
    cat = store.load()
    rows = _rows()
    assert rows
    assert [e["id"] for e in rows if not cat.platform_eligible(e)] == []


def test_treg_key_searches_only_the_shared_library():
    search = next(e for e in _rows() if e["path"] == "/search/videos")
    assert search["platform_request"] == {"body.scope": "virlo_library"}


def test_key_rides_in_a_bearer_header():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("virloai"))
    assert [(b["name"], b["format"]) for b in bindings] == [("Authorization", "Bearer {secret}")]


async def test_key_check_refuses_a_bad_key_on_the_free_balance_route(clients, monkeypatch):
    def probe(request):
        assert (request.method, request.url.path) == ("GET", "/v1/account/balance")
        if request.headers.get("authorization") != "Bearer virlo_tkn_good":
            return httpx.Response(401, json={"message": "Invalid or inactive API key", "error": "Unauthorized",
                                             "statusCode": 401, "code": "invalid_api_key"})
        return httpx.Response(200, json={"data": {"balance": "$1.00", "credits_remaining": 100,
                                                  "status": "active", "auto_top_up": None}})

    async with AsyncClient(transport=httpx.MockTransport(probe)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        bad = await clients.post("/connections/token", json={"provider": "virloai", "token": "virlo_tkn_bad"})
        assert bad.status_code == 422 and "rejected" in bad.text
        good = await clients.post("/connections/token", json={"provider": "virloai", "token": "virlo_tkn_good"})
        assert good.status_code == 200, good.text


async def test_capacity_reads_the_free_balance_route():
    def probe(request):
        assert str(request.url) == "https://api.virlo.ai/v1/account/balance"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"data": {"balance": "$144.81", "credits_remaining": 14481,
                                                  "status": "active", "auto_top_up": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._virloai(client, "test-key")
    assert row == {"value": 14481, "unit": "credits", "note": "prepaid credits, shared with the Virlo app"}


@pytest.mark.parametrize("payload", [
    {"data": {"credits_remaining": None}},
    {"data": {"credits_remaining": "14481"}},
    {"data": {"credits_remaining": -1}},
    {"data": None},
    {},
])
async def test_capacity_refuses_a_balance_it_cannot_trust(payload):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=payload)
    )) as client:
        with pytest.raises(ValueError, match="valid credit balance"):
            await collectors._virloai(client, "test-key")
