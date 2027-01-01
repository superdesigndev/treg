"""AgentLine inbound credit on treg's key (docs/context/architecture/team-accounts.md): a row the main
account serves, so the ownership check on the number is what keeps one team from paying into another
team's numbers."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient

from treg.application import team_accounts as team_accounts_app
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain import provider_resources
from treg.infra.db import session_maker

from test_marketplace_call import _balance
from test_team_accounts import FakeAccountApi, _org_id

EP = "agentline.numbers.inbound_credit.add"
MAIN_KEY = "PLATFORM-AGENTLINE-KEY"


def _answer(applied: bool = True) -> bytes:
    return json.dumps({"number_id": "num_owned", "inbound_cap_usd": 5.0, "inbound_used_usd": 0.0,
                       "inbound_remaining_usd": 5.0, "applied": applied}).encode()


class Upstream:
    def __init__(self, body: bytes) -> None:
        self.body, self.sent = body, []

    async def relay(self, request, upstream_url, tool, secrets, client, drop_params=None,
                    force_identity=False, before_outbound=None, **_):
        if before_outbound is not None:
            await before_outbound()
        body = b"".join([chunk async for chunk in request.body_stream()]) if request.has_body else b""
        self.sent.append((upstream_url, tool.bindings, body))

        async def _stream():
            yield self.body

        async def _close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), _stream(), _close)


@pytest.fixture
def agentline_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_AGENTLINE", MAIN_KEY)
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "agentline")
    get_settings.cache_clear()
    api = FakeAccountApi()
    monkeypatch.setitem(team_accounts_app._APIS, "agentline", api)
    upstream = Upstream(_answer())
    monkeypatch.setattr(call_service, "relay", upstream.relay)
    yield upstream, api
    get_settings.cache_clear()


async def _own_number(clients: AsyncClient, number_id: str = "num_owned") -> None:
    async with session_maker() as db:
        await provider_resources.register(db, org_id=await _org_id(clients), provider="agentline",
                                          resource_kind="number", upstream_id=number_id,
                                          display_name="+15555550100", created_by="agent",
                                          source_call_id="c1")
        await db.commit()


async def _add(clients: AsyncClient, body: dict, number_id: str = "num_owned"):
    return await clients.put(f"/call/{EP}?number_id={number_id}", json=body)


async def test_credit_is_added_with_the_main_key_and_charged_exactly(clients, agentline_on):
    upstream, api = agentline_on
    await _own_number(clients)
    before = await _balance(clients)
    r = await _add(clients, {"increase_by_usd": 0.5, "idempotency_key": "num_owned:credit-1"})
    assert r.status_code == 200, r.text
    assert before - await _balance(clients) == 500_000, "the credit added, no more"
    [(url, bindings, body)] = upstream.sent
    assert url.endswith("/v1/numbers/num_owned/inbound-cap")
    assert bindings and not any("team_account" in b for b in bindings), "the main key, not a team's"
    assert json.loads(body) == {"increase_by_usd": 0.5, "idempotency_key": "num_owned:credit-1"}
    assert api.created == [], "no team account is opened for a main-account row"


async def test_another_teams_number_is_refused_before_anything_is_sent(clients, agentline_on):
    upstream, _ = agentline_on
    before = await _balance(clients)
    r = await _add(clients, {"increase_by_usd": 2.5}, number_id="num_someone_elses")
    assert r.status_code in (403, 404), r.text
    assert upstream.sent == [] and await _balance(clients) == before


async def test_a_retry_the_provider_recognises_is_free(clients, agentline_on):
    upstream, _ = agentline_on
    await _own_number(clients)
    upstream.body = _answer(applied=False)
    before = await _balance(clients)
    r = await _add(clients, {"increase_by_usd": 0.5, "idempotency_key": "num_owned:credit-1"})
    assert r.status_code == 200, r.text
    assert await _balance(clients) == before


@pytest.mark.parametrize("body", [
    {"cap_usd": 100},
    {"increase_by_usd": 2.5, "cap_usd": 100},
    {"increase_by_usd": 0},
    {"increase_by_usd": 51},
    {"increase_by_usd": 0.5, "idempotency_key": "credit-1"},
])
async def test_only_a_bounded_increase_with_the_numbers_own_purchase_ids_is_accepted(
        clients, agentline_on, body):
    upstream, _ = agentline_on
    await _own_number(clients)
    before = await _balance(clients)
    r = await _add(clients, body)
    assert r.status_code == 400, r.text
    assert upstream.sent == [] and await _balance(clients) == before


async def test_no_other_query_parameter_reaches_the_main_key(clients, agentline_on):
    upstream, _ = agentline_on
    await _own_number(clients)
    r = await clients.put(f"/call/{EP}?number_id=num_owned&cap_usd=1000", json={"increase_by_usd": 0.5})
    assert r.status_code == 400, r.text
    assert upstream.sent == []
