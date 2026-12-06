"""TinyFish catalog, per-step settlement, and wallet-capacity integration."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlmodel import select

from treg.application import asynctasks as task_app
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.capacity import collectors
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord
from treg.timeutil import utcnow_naive


def _response(status: int, document: object) -> UpstreamResponse:
    body = json.dumps(document).encode()

    async def stream():
        yield body

    async def close():
        return None

    return UpstreamResponse(status, ((b"content-type", b"application/json"),), stream(), close)


@pytest.fixture
def tinyfish_platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TINYFISH", "test-platform-tinyfish")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tinyfish")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(("terminal_status", "steps", "task_status", "settled_micro"), [
    ("COMPLETED", 3, "settled", 48_000),
    ("CANCELLED", 0, "settled", 0),
])
async def test_tinyfish_agent_holds_requested_ceiling_then_settles_terminal_steps(
    clients, monkeypatch, tinyfish_platform, terminal_status, steps, task_status, settled_micro,
):
    async def submit(*_args, **_kwargs):
        return _response(200, {"run_id": "tinyfish-run-1", "status": "PENDING"})

    monkeypatch.setattr(call_service, "relay", submit)
    response = await clients.post("/call/tinyfish.web.agent.run", json={
        "url": "https://example.com",
        "goal": "Return the heading.",
        "browser_profile": "lite",
        "agent_config": {"max_steps": 10},
    })
    assert response.status_code == 200, response.text

    async with session_maker() as db:
        row = (await db.execute(select(AsyncTaskRecord).where(
            AsyncTaskRecord.task_id == "tinyfish-run-1"))).scalar_one()
        assert row.reserved_micro == 160_000
        amount = dict(row.settlement_basis["amount"])
        assert amount.pop("request")["body"]["goal"] == "Return the heading."
        assert amount == {
            "kind": "usage", "path": "num_of_steps", "unit": "step", "unit_micro": 16_000,
        }
        row.next_check_at = utcnow_naive() - timedelta(seconds=1)
        call_id = row.call_id
        await db.commit()

    async def completed(_row, _client):
        return 200, json.dumps({
            "run_id": "tinyfish-run-1", "status": terminal_status,
            "num_of_steps": steps, "result": {"heading": "Example Domain"},
        }).encode()

    monkeypatch.setattr(task_app, "_poll", completed)
    result = await task_app.settle_due()
    assert result.settled == (task_status == "settled")
    assert result.released == (task_status == "released")
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        assert row.status == task_status
        assert row.settled_micro == settled_micro


async def test_tinyfish_wallet_collector():
    def probe(request):
        assert request.method == "GET"
        assert request.url == "https://agent.tinyfish.ai/v1/wallet"
        assert request.headers["x-api-key"] == "test"
        return httpx.Response(200, json={
            "available_balance": "75.904",
            "currency": "usd",
            "auto_reload": {"state": "unconfigured"},
            "rates": {"meters": [{"product": "Agent", "rate": "0.016", "unit": "step"}]},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._tinyfish(client, "test")
    assert row == {
        "value": 75.904, "unit": "USD", "note": "vendor auto-reload unconfigured",
    }


@pytest.mark.parametrize("value", [None, True, "NaN", "Infinity", -1, "bad"])
async def test_tinyfish_wallet_rejects_invalid_balances(value):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"available_balance": value})
    )) as client:
        with pytest.raises(ValueError):
            await collectors._tinyfish(client, "test")
