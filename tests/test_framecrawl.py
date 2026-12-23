"""Framecrawl jobs always use the customer's account, even on a failed call."""

import json

import httpx
import pytest

from treg.api import app
from treg.config import get_settings

CREATE = "/call/framecrawl.web.video.transcribe"
READ = "/call/framecrawl.web.video.transcript?job_id=batch_0123456789abcdef"
JOB = {"items": [{"url": "https://example.com/video"}], "spend_limit_cents": 25,
       "idempotency_key": "test-job-1"}


@pytest.fixture
def platform_key(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FRAMECRAWL", "test-platform")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "framecrawl")
    monkeypatch.setenv("TREG_OWN_KEY_FALLBACK", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_framecrawl_requires_customer_key(clients, platform_key, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: pytest.fail("unexpected provider request"))) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        for response in (await clients.post(CREATE, json=JOB), await clients.get(READ)):
            assert response.status_code == 404, response.text
            assert "Framecrawl" in response.text


@pytest.mark.parametrize("status", [202, 402, 429])
async def test_framecrawl_customer_job(clients, platform_key, monkeypatch, status):
    calls = []

    def reply(code, data):
        return httpx.Response(code, headers={"content-type": "application/json"},
                              stream=httpx.ByteStream(json.dumps(data).encode()))

    def provider(request):
        assert request.headers["authorization"] == "Bearer test-customer"
        calls.append(request.url.path)
        if request.url.path == "/mcp":
            assert json.loads(request.content)["method"] == "ping"
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        if request.method == "POST":
            assert json.loads(request.content) == JOB
            return reply(status, {"id": "batch_0123456789abcdef"} if status == 202
                                  else {"detail": "insufficient balance"})
        return reply(200, {"status": "completed", "spent_cents": 24})

    org = (await clients.get("/orgs")).json()[0]["org_id"]
    balance = f"/orgs/{org}/balance"
    before = (await clients.get(balance)).json()
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        connected = await clients.post("/connections/token",
                                       json={"provider": "framecrawl", "token": "test-customer"})
        assert connected.status_code == 200, connected.text
        response = await clients.post(CREATE, json=JOB)
        assert response.status_code == status, response.text
        assert calls == ["/mcp", "/v1/batch/jobs"]
        if status == 202:
            result = await clients.get(READ)
            assert result.status_code == 200, result.text
            assert result.json()["spent_cents"] == 24
            assert calls[-1] == "/v1/batch/jobs/batch_0123456789abcdef"
    assert (await clients.get(balance)).json() == before


async def test_framecrawl_requires_one_capped_job(clients, monkeypatch):
    await clients.post("/secrets", json={"name": "framecrawl", "value": "test-customer"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: pytest.fail("invalid job reached provider"))) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        for body in ({"items": JOB["items"], "idempotency_key": "retry"},
                     *(dict(JOB, spend_limit_cents=v) for v in (None, True, 0, -1, 1.5, "25")),
                     dict(JOB, items=[{}]), dict(JOB, items=JOB["items"] * 2),
                     dict(JOB, idempotency_key=""), dict(JOB, webhook_url="https://example.com")):
            response = await clients.post(CREATE, json=body)
            assert response.status_code == 400, response.text
