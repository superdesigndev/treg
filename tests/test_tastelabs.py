"""Taste Labs: the key is checked on the free account route, the capacity sweep reads that route's credits,
and a finished job costs what Taste Labs says it
charged."""
import json
from datetime import timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg import oauth_providers
from treg.api import app
from treg.application import asynctasks as task_app
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.capacity import collectors
from treg.domain.catalog import store
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord
from treg.timeutil import utcnow_naive

STYLEGUIDE = "tastelabs.companies.brand.styleguide"
JOB = "a8c6cc6e-bbb5-4fe3-a72f-e45247876a7a"


def test_every_tool_but_the_account_read_runs_on_treg_key():
    cat = store.load()
    rows = [e for e in cat.endpoints if e.get("provider") == "tastelabs"]
    assert [e["id"] for e in rows if not cat.platform_eligible(e)] == ["tastelabs.account.usage"]


def test_key_rides_in_its_own_header():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("tastelabs"))
    assert [(b["name"], b["format"]) for b in bindings] == [("X-API-Key", "{secret}")]


async def test_key_check_refuses_a_bad_key_on_the_free_account_route(clients, monkeypatch):
    def probe(request):
        assert (request.method, request.url.path) == ("GET", "/v2/account")
        if request.headers.get("x-api-key") != "taste_good":
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "Invalid API key"}})
        return httpx.Response(200, json={"account": {"kind": "personal"}, "credits": {"balance": 200}})

    async with AsyncClient(transport=httpx.MockTransport(probe)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        bad = await clients.post("/connections/token", json={"provider": "tastelabs", "token": "taste_bad"})
        assert bad.status_code == 422 and "rejected" in bad.text
        good = await clients.post("/connections/token", json={"provider": "tastelabs", "token": "taste_good"})
        assert good.status_code == 200, good.text


async def _collect(payload):
    def probe(request):
        assert str(request.url) == "https://api.tastelabs.com/v2/account"
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        return await collectors._tastelabs(client, "test-key")


async def test_capacity_reads_the_free_account_route():
    assert await _collect({"credits": {"balance": 940}}) == {"value": 940, "unit": "credits", "note": ""}


@pytest.mark.parametrize("payload", [
    {"credits": {"balance": None}}, {"credits": {"balance": "940"}}, {"credits": {"balance": -1}},
    {"credits": None}, {},
])
async def test_capacity_refuses_a_balance_it_cannot_trust(payload):
    with pytest.raises(ValueError, match="valid credit balance"):
        await _collect(payload)


@pytest.mark.parametrize("terminal,charged", [
    ({"status": "completed", "credits_charged": 20, "error": None, "result": {"colors": {}}}, True),
    ({"status": "completed", "credits_charged": 0, "error": None, "result": {"colors": {}}}, False),
    ({"status": "completed", "credits_charged": None, "result": None,
      "error": {"code": "RESULT_UNAVAILABLE", "message": "The stored result cannot be read."}}, False),
    ({"status": "failed", "credits_charged": 0, "result": None,
      "error": {"code": "EXTRACTION_FAILED", "message": "The page did not load."}}, False),
])
async def test_an_extraction_costs_what_taste_says_it_charged(clients, monkeypatch, terminal, charged):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TASTELABS", "test-platform-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tastelabs")
    get_settings.cache_clear()

    async def relay(*_args, **_kwargs):
        async def stream():
            yield json.dumps({"id": JOB, "status": "queued"}).encode()

        async def close():
            return None

        return UpstreamResponse(202, ((b"content-type", b"application/json"),), stream(), close)

    async def poll(_row, _client):
        return 200, json.dumps({"id": JOB, **terminal}).encode()

    monkeypatch.setattr(call_service, "relay", relay)
    monkeypatch.setattr(task_app, "_poll", poll)
    try:
        started = await clients.post(f"/call/{STYLEGUIDE}", json={"url": "https://tastelabs.com"})
        assert started.status_code == 202, started.text
        async with session_maker() as db:
            row = (await db.execute(select(AsyncTaskRecord))).scalars().one()
            row.next_check_at = utcnow_naive() - timedelta(seconds=1)
            await db.commit()
        await task_app.settle_due()
        async with session_maker() as db:
            row = (await db.execute(select(AsyncTaskRecord))).scalars().one()
        assert row.settled_micro == (row.reserved_micro if charged else 0)
    finally:
        get_settings.cache_clear()
