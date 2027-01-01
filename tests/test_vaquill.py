import json

import httpx
import pytest

from treg.api import app
from treg.config import get_settings


@pytest.fixture
def vaquill(clients, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "vaquill")
    monkeypatch.setenv("TREG_PLATFORM_KEY_VAQUILL", "shared")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_unpriced_additions_never_reach_vaquill(clients, vaquill, monkeypatch):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(app.state, "http", client)
        for tool, body in [
            ("search.statutes", {"query": "copyright", "includeBody": True}),
            ("case.resolve", {"text": "384 U.S. 436"}),
            ("case.resolve", {"citations": ["384 U.S. 436"], "includeStatus": True}),
            ("case.resolve", {"citations": ["384 U.S. 436"] * 101}),
        ]:
            response = await clients.post(f"/call/vaquill.law.{tool}", json=body)
            assert response.status_code == 400, response.text
        response = await clients.get("/call/vaquill.law.statute.detail?act_id=USC_T42_C21_S1983&include=body")
        assert response.status_code == 400, response.text
        assert not calls


async def test_only_shared_key_pays_the_reported_net_charge_on_empty_results(clients, vaquill, monkeypatch):
    keys = []

    def upstream(request):
        keys.append(request.headers["x-api-key"])
        if request.url.path.endswith("/credits/balance"):
            return httpx.Response(200, json={"creditsRemaining": 20})
        credits = 0 if "state" in json.loads(request.content) else 2
        body = json.dumps({"results": [], "creditsConsumed": credits}).encode()
        return httpx.Response(200, stream=httpx.ByteStream(body))

    url = "/call/vaquill.law.search.statutes"
    query = {"query": "unmatched phrase", "matchType": "phrase"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(app.state, "http", client)
        for body, charge in [(query, "20000"), ({**query, "state": "tx"}, "0")]:
            response = await clients.post(url, json=body)
            assert response.status_code == 200, response.text
            assert response.headers.get("X-Treg-Cost-Micro", "0") == charge
        connected = await clients.post("/connections/token", json={"provider": "vaquill", "token": "own-key"})
        assert connected.status_code == 200, connected.text
        response = await clients.post(url, json=query)
        assert response.status_code == 200, response.text
        assert response.headers.get("X-Treg-Cost-Micro", "0") == "0"
        assert keys == ["shared", "shared", "own-key", "own-key"]


async def test_repeated_citation_request_gets_a_receipt_without_the_legal_text(clients, vaquill, monkeypatch):
    calls = []

    def upstream(request):
        calls.append(request)
        body = b'{"available": true, "plain": "example text", "creditsConsumed": 3}'
        return httpx.Response(200, stream=httpx.ByteStream(body))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(app.state, "http", client)
        url = "/call/vaquill.law.statute.text"
        params = {"act_id": "42 USC 1983"}
        headers = {"Idempotency-Key": "read-statute"}
        first = await clients.get(url, params=params, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["plain"] == "example text"
        assert first.headers["X-Treg-Cost-Micro"] == "30000"
        retry = await clients.get(url, params=params, headers=headers)
        assert retry.status_code == 410, retry.text
        assert retry.json()["detail"]["error"] == "idempotency_response_not_retained"
        assert "example text" not in retry.text
        assert len(calls) == 1
