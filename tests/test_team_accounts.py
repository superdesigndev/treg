"""Team accounts (docs/context/architecture/team-accounts.md): on treg's key, a provider marked
`team_accounts` serves each team from its own sub-account that treg opens under its main account.
The relay injects the team's key, never the main key; the team never sees it."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg import api as A, oauth_providers
from treg.application import asynctasks as task_app
from treg.application import team_accounts as team_accounts_app
from treg.application.call.types import GatewayFailed, UpstreamRequest, UpstreamResponse
from treg.domain import team_accounts
from treg.infra import agentline_accounts, credential_cipher
from treg.infra.db import session_maker
from treg.infra.upstream.relay import relay
from treg.models import AsyncTaskRecord, Org, TeamAccount, Tool
from treg.timeutil import utcnow_naive

from test_marketplace_call import EP, _dropleads_response, platform_on  # noqa: F401

MAIN_KEY = "PLATFORM-TIKHUB-KEY"


class FakeAccountApi:
    """The provider's sub-account API: hands out a new key per create or rotate."""

    def __init__(self, *, existing: str = "", fail: bool = False) -> None:
        self.created: list[str] = []
        self.rotated: list[str] = []
        self.main_keys: list[str] = []
        self.existing = existing
        self.fail = fail

    async def create(self, client, main_key, *, external_id, name):
        self.main_keys.append(main_key)
        self.created.append(external_id)
        if self.fail:
            raise agentline_accounts.AccountApiError("create", 500, "boom")
        if self.existing:
            return agentline_accounts.Opened(account_ref=self.existing, key="")
        return agentline_accounts.Opened(account_ref=f"sub-{len(self.created)}",
                                         key=f"TEAM-KEY-{len(self.created)}")

    async def rotate(self, client, main_key, account_ref):
        self.main_keys.append(main_key)
        self.rotated.append(account_ref)
        return f"ROTATED-KEY-{len(self.rotated)}"


@pytest.fixture
def team_accounts_on(platform_on, monkeypatch):
    """tikhub, on treg's key, behaves as a provider with team accounts."""
    provider = oauth_providers.REGISTRY["tikhub"]
    monkeypatch.setitem(oauth_providers.REGISTRY, "tikhub", dataclasses.replace(provider, team_accounts=True))
    api = FakeAccountApi()
    monkeypatch.setitem(team_accounts_app._APIS, "tikhub", api)
    return api


async def _org_id(clients: AsyncClient) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _rows(org_id: int) -> list[TeamAccount]:
    async with session_maker() as db:
        return list((await db.execute(select(TeamAccount).where(TeamAccount.org_id == org_id))).scalars())


async def _set_balance(org_id: int, micro: int) -> None:
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.balance_micro = micro
        await db.commit()


# ---- opening the account -------------------------------------------------------------------------

async def test_the_first_call_opens_the_teams_account_and_sends_its_key(clients, team_accounts_on):
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 200, r.text
    assert r.json()["auth"] == "Bearer TEAM-KEY-1", "the team's key, never treg's main key"
    org_id = await _org_id(clients)
    assert team_accounts_on.created == [f"treg-{org_id}-1"]
    assert team_accounts_on.main_keys == [MAIN_KEY], "the account is opened with the main key"
    [row] = await _rows(org_id)
    assert row.status == team_accounts.ACTIVE and row.account_ref == "sub-1" and row.lease == ""
    assert row.sealed_key and "TEAM-KEY-1" not in row.sealed_key, "the key is stored sealed"

    r = await clients.get(f"/call/{EP}?aweme_id=2")
    assert r.json()["auth"] == "Bearer TEAM-KEY-1"
    assert len(team_accounts_on.created) == 1, "opened once, then reused"


async def test_a_team_without_credit_gets_no_account(clients, team_accounts_on):
    org_id = await _org_id(clients)
    await _set_balance(org_id, 0)
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["error"] == "team_account_needs_credit"
    assert team_accounts_on.created == [] and await _rows(org_id) == []


async def test_a_team_on_the_money_allowance_with_no_money_gets_no_account(clients, team_accounts_on, monkeypatch):
    from treg.application.call import allowance as call_allowance

    monkeypatch.setattr(call_allowance, "enabled_for", lambda org_id: True)
    org_id = await _org_id(clients)
    await _set_balance(org_id, 0)
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["error"] == "team_account_needs_credit"
    assert team_accounts_on.created == [] and await _rows(org_id) == []


async def test_money_held_in_the_teams_allowance_counts_as_credit(clients, team_accounts_on):
    from treg.domain.money import allowance as money_allowance
    from treg.models import Hold

    org_id = await _org_id(clients)
    await _set_balance(org_id, 0)
    async with session_maker() as db:
        db.add(Hold(id=money_allowance.allowance_id(org_id), org_id=org_id, amount_micro=500_000,
                    allowance=True))
        await db.commit()
    async with httpx.AsyncClient() as client:
        key = await team_accounts_app.key_for(org_id, "tikhub", client, may_open=True)
    assert key == "TEAM-KEY-1" and team_accounts_on.created == [f"treg-{org_id}-1"]


async def test_a_team_with_an_account_keeps_using_it_at_any_balance(clients, team_accounts_on, monkeypatch):
    org_id = await _org_id(clients)
    assert (await clients.get(f"/call/{EP}?aweme_id=1")).status_code == 200
    await _set_balance(org_id, 0)
    r = await clients.get(f"/call/{EP}?aweme_id=2")
    assert r.status_code == 402, "a paid call still needs money"
    assert r.json()["detail"]["error"] != "team_account_needs_credit"


async def test_an_account_opened_by_a_crashed_attempt_gets_a_new_key(clients, team_accounts_on):
    team_accounts_on.existing = "sub-old"
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 200, r.text
    assert r.json()["auth"] == "Bearer ROTATED-KEY-1"
    assert team_accounts_on.rotated == ["sub-old"]
    [row] = await _rows(await _org_id(clients))
    assert row.status == team_accounts.ACTIVE and row.account_ref == "sub-old"


async def test_a_refused_opening_charges_nothing_and_the_next_call_retries(clients, team_accounts_on):
    org_id = await _org_id(clients)
    team_accounts_on.fail = True
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "team_account_unavailable", r.text
    [row] = await _rows(org_id)
    assert row.status == team_accounts.OPENING and row.lease == "", "the next call need not wait"
    team_accounts_on.fail = False
    assert (await clients.get(f"/call/{EP}?aweme_id=2")).status_code == 200
    assert team_accounts_on.created == [f"treg-{org_id}-1"] * 2, "the same id: never a second account"


async def test_the_teams_own_key_wins_and_opens_nothing(clients, team_accounts_on):
    await clients.post("/secrets", json={"name": "tikhub", "value": "OWNKEY"})
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.json()["auth"] == "Bearer OWNKEY"
    assert team_accounts_on.created == [] and await _rows(await _org_id(clients)) == []


async def test_a_failing_own_key_is_never_replayed_on_the_team_account(clients, team_accounts_on, monkeypatch):
    from test_own_key_fallback import Provider
    from treg.application.call import service as call_service

    await clients.post("/secrets", json={"name": "tikhub", "value": "own-key"})
    provider = Provider((401, b'{"detail":"no"}'), (200, b"{}"))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 401 and "x-treg-served-via" not in r.headers
    assert provider.keys == ["own"], "the team account is another account: no fallback there"
    assert team_accounts_on.created == []


async def test_the_key_is_never_listed_as_a_team_secret(clients, team_accounts_on):
    assert (await clients.get(f"/call/{EP}?aweme_id=1")).status_code == 200
    listed = (await clients.get("/secrets")).text
    assert "TEAM-KEY-1" not in listed and "tikhub" not in listed


async def test_an_echoed_team_key_is_masked_in_an_error_answer(clients, team_accounts_on, monkeypatch):
    def upstream(request):
        return _dropleads_response(401, {"detail": f"bad key {request.headers['authorization']}"})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert "TEAM-KEY-1" not in r.text, r.text


async def test_team_account_answers_never_enter_the_archive(clients, team_accounts_on, posthog_events):
    assert (await clients.get(f"/call/{EP}?aweme_id=1")).status_code == 200
    [event] = [e for e in await posthog_events() if e["properties"].get("endpoint_id") == EP]
    assert event["properties"]["cache_outcome"] == "team_account"


async def test_providers_without_team_accounts_are_unchanged(clients, platform_on):
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.json()["auth"] == f"Bearer {MAIN_KEY}"
    assert await _rows(await _org_id(clients)) == []


# ---- leases --------------------------------------------------------------------------------------

async def test_one_process_at_a_time_opens_an_account(clients):
    org_id = await _org_id(clients)
    async with session_maker() as db:
        first = await team_accounts.claim(db, org_id, "tikhub")
        await db.commit()
        assert first is not None and first.external_id == f"treg-{org_id}-1"
        assert await team_accounts.claim(db, org_id, "tikhub") is None, "the lease is held"
        later = await team_accounts.claim(db, org_id, "tikhub",
                                          now=utcnow_naive() + team_accounts.LEASE + timedelta(seconds=1))
        await db.commit()
        assert later is not None and later.lease != first.lease, "a stale lease is taken over"
        assert not await team_accounts.activate(db, first, account_ref="x", sealed_key="y"), \
            "the first holder lost its lease and may not record a result"
        assert await team_accounts.activate(db, later, account_ref="x", sealed_key="y")
        await db.commit()


async def test_a_concurrent_first_call_is_told_to_retry(clients, team_accounts_on):
    org_id = await _org_id(clients)
    async with session_maker() as db:
        await team_accounts.claim(db, org_id, "tikhub")
        await db.commit()
    r = await clients.get(f"/call/{EP}?aweme_id=1")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "team_account_opening", r.text
    assert r.headers.get("retry-after")
    assert team_accounts_on.created == []


async def test_a_closed_accounts_id_is_never_reused(clients):
    org_id = await _org_id(clients)
    async with session_maker() as db:
        claim = await team_accounts.claim(db, org_id, "tikhub")
        await team_accounts.activate(db, claim, account_ref="a", sealed_key="s")
        row = await team_accounts.current(db, org_id, "tikhub")
        row.status = team_accounts.CLOSED
        await db.commit()
        again = await team_accounts.claim(db, org_id, "tikhub")
        await db.commit()
    assert again.external_id == f"treg-{org_id}-2"


# ---- the relay and the worker --------------------------------------------------------------------

async def _empty():
    if False:
        yield b""


async def test_the_relay_never_falls_back_to_the_main_key(team_accounts_on):
    provider = oauth_providers.get("tikhub")
    tool = Tool(org_id=1, name=EP, owner="t", base_url=provider.base_url, host="api.tikhub.io",
                bindings=oauth_providers.platform_bindings(provider))
    assert all(b.get("team_account") == "tikhub" for b in tool.bindings)
    request = UpstreamRequest(method="GET", raw_headers=(), query_items=(), body_stream=_empty, has_body=False)
    with credential_cipher.call_scope(), pytest.raises(GatewayFailed) as failed:
        await relay(request, provider.base_url + "/x", tool, [], httpx.AsyncClient())
    assert failed.value.kind == "injection_failed"


def test_a_row_the_main_account_serves_injects_the_main_key(team_accounts_on, monkeypatch):
    from treg.application.call import keyslots
    monkeypatch.setattr(keyslots, "account_of", lambda endpoint_id: "primary")
    assert not any(b.get("team_account") for b in keyslots.bindings("tikhub", None, EP))
    monkeypatch.setattr(keyslots, "account_of", lambda endpoint_id: None)
    assert all(b.get("team_account") for b in keyslots.bindings("tikhub", None, EP))


async def test_a_task_is_polled_with_its_teams_key(clients, team_accounts_on, monkeypatch):
    assert (await clients.get(f"/call/{EP}?aweme_id=1")).status_code == 200
    org_id = await _org_id(clients)
    seen = {}

    async def fake_relay(request, url, tool, *args, **kwargs):
        seen["key"] = credential_cipher.team_key("tikhub")

        async def stream():
            yield b'{"status": "Success"}'

        async def close():
            return None

        return UpstreamResponse(200, (), stream(), close)

    monkeypatch.setattr(task_app, "relay", fake_relay)
    row = AsyncTaskRecord(
        call_id="q-1", org_id=org_id, provider="tikhub", endpoint_id=EP, task_id="t-1",
        reserved_micro=1, next_check_at=utcnow_naive(),
        descriptor={"poll": {"endpoint": EP, "param": {"in": "queryParams", "name": "aweme_id"}}})
    await task_app._poll(row, None)
    assert seen["key"] == "TEAM-KEY-1"
    assert credential_cipher.team_key("tikhub") == "", "held for that poll only"


# ---- AgentLine's sub-account API ----------------------------------------------------------------

def _agentline(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_agentline_create_rotate_and_close():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers["authorization"]))
        if request.url.path == "/v1/sub-accounts":
            return httpx.Response(200, json={"sub_account_id": "s-1", "api_key": "al_live_NEW", "status": "active"})
        if request.url.path.endswith("/keys/rotate"):
            return httpx.Response(200, json={"sub_account_id": "s-1", "api_key": "al_live_ROT"})
        return httpx.Response(200, json={"sub_account_id": "s-1", "status": "closed", "already_closed": False})

    async with _agentline(handler) as client:
        opened = await agentline_accounts.create(client, "MAIN", external_id="treg-1-1", name="t")
        assert opened == agentline_accounts.Opened(account_ref="s-1", key="al_live_NEW")
        assert await agentline_accounts.rotate(client, "MAIN", "s-1") == "al_live_ROT"
        assert (await agentline_accounts.close(client, "MAIN", "s-1"))["status"] == "closed"
    assert [(m, p) for m, p, _ in seen] == [
        ("POST", "/v1/sub-accounts"), ("POST", "/v1/sub-accounts/s-1/keys/rotate"),
        ("POST", "/v1/sub-accounts/s-1/close")]
    assert {auth for *_, auth in seen} == {"Bearer MAIN"}


async def test_agentline_an_existing_account_comes_back_without_a_key():
    def handler(request):
        return httpx.Response(409, json={"detail": "exists", "sub_account_id": "s-9", "status": "active"})

    async with _agentline(handler) as client:
        opened = await agentline_accounts.create(client, "MAIN", external_id="treg-1-1", name="t")
    assert opened == agentline_accounts.Opened(account_ref="s-9", key="")


async def test_agentline_a_closed_external_id_is_an_error_and_no_error_carries_a_key():
    def handler(request):
        if request.url.path == "/v1/sub-accounts":
            return httpx.Response(409, json={"detail": "closed", "sub_account_id": "s-9", "status": "closed"})
        return httpx.Response(401, json={"detail": "Invalid or revoked API key / OAuth token."})

    async with _agentline(handler) as client:
        with pytest.raises(agentline_accounts.AccountApiError) as closed:
            await agentline_accounts.create(client, "MAIN-SECRET", external_id="treg-1-1", name="t")
        with pytest.raises(agentline_accounts.AccountApiError) as refused:
            await agentline_accounts.rotate(client, "MAIN-SECRET", "s-9")
        with pytest.raises(agentline_accounts.AccountApiError):
            await agentline_accounts.close(client, "MAIN-SECRET", "../other")
    assert closed.value.status == 409 and refused.value.status == 401
    assert "MAIN-SECRET" not in str(closed.value) + str(refused.value)
