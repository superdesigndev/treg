"""Own-key fallback (proxy-model.md "Own-key fallback"): a catalog call the team's own key failed
(401, 402, 403, 429, or held out of credit) is sent once more on treg's key as its own metered
child, and its answer is relayed unaltered; anything else keeps the own key's answer."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from treg import audit
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.infra import own_key_credit
from treg.infra.db import session_maker
from treg.models import CallRecord

from test_marketplace_call import EP, EP_MICRO, _balance, platform_on  # noqa: F401

OWN_KEY = "org.own-Q7-secret"
OK = b'{"comments":[{"id":1}]}'


class Provider:
    """Answers each call from `answers` in turn and records which key it was sent with."""

    def __init__(self, *answers: tuple[int, bytes]):
        self.answers, self.keys = list(answers), []

    async def relay(self, request, upstream_url, tool, secrets, client, drop_params=None,
                    force_identity=False, before_outbound=None, **_):
        if before_outbound is not None:
            await before_outbound()
        treg = any("platform_setting" in b for b in tool.bindings or [])
        self.keys.append("treg" if treg else "own")
        status, body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

        async def _stream():
            yield body

        async def _close():
            return None

        return UpstreamResponse(status, ((b"content-type", b"application/json"),), _stream(), _close)


@pytest.fixture(autouse=True)
def _fresh():
    for table in (own_key_credit._streaks, own_key_credit._suspects, own_key_credit._armed):
        table.clear()
    yield
    for table in (own_key_credit._streaks, own_key_credit._suspects, own_key_credit._armed):
        table.clear()
    get_settings.cache_clear()


async def _own_key(clients: AsyncClient) -> None:
    r = await clients.post("/secrets", json={"name": "tikhub", "value": OWN_KEY})
    assert r.status_code in (200, 201), r.text


async def _rows() -> list[CallRecord]:
    await audit.drain()
    async with session_maker() as db:
        return (await db.execute(select(CallRecord).order_by(CallRecord.id))).scalars().all()


@pytest.mark.parametrize("status", [401, 402, 403, 429])
async def test_a_failed_own_key_is_served_on_treg_key_and_metered(
        clients: AsyncClient, platform_on, monkeypatch, status):
    await _own_key(clients)
    provider = Provider((status, b'{"detail":"no"}'), (200, OK))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    before = await _balance(clients)

    r = await clients.get(f"/call/{EP}?aweme_id=7")

    assert r.status_code == 200 and r.content == OK
    assert provider.keys == ["own", "treg"]
    assert r.headers["x-treg-served-via"] == "own-key-fallback"
    assert r.headers["x-treg-own-key-status"] == str(status)
    assert r.headers["x-treg-cost-micro"] == str(EP_MICRO)
    assert r.headers["x-treg-fallback-call-id"] == r.headers["x-treg-call-id"] + ":fallback"
    assert before - await _balance(clients) == EP_MICRO
    rows = await _rows()
    root = r.headers["x-treg-call-id"]
    assert [(row.credential_tier, row.status_code, row.call_ref) for row in rows] == [
        ("credential", status, root), ("platform", 200, f"{root}:fallback")]


async def test_a_caller_error_keeps_the_own_key_answer(clients: AsyncClient, platform_on,
                                                       monkeypatch):
    await _own_key(clients)
    provider = Provider((400, b'{"detail":"bad aweme_id"}'))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 400 and b"bad aweme_id" in r.content
    assert provider.keys == ["own"] and "x-treg-served-via" not in r.headers


async def test_a_team_that_turned_it_off_keeps_the_own_key_answer(
        clients: AsyncClient, platform_on, monkeypatch):
    await _own_key(clients)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    r = await clients.patch(f"/orgs/{org_id}/settings", json={"own_key_fallback": False})
    assert r.status_code == 200 and r.json()["own_key_fallback"] is False
    provider = Provider((402, b'{"detail":"Insufficient balance"}'), (200, OK))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    before = await _balance(clients)

    r = await clients.get(f"/call/{EP}?aweme_id=7")

    assert r.status_code == 402 and provider.keys == ["own"]
    assert await _balance(clients) == before


async def test_the_deploy_switch_turns_it_off(clients: AsyncClient, platform_on, monkeypatch):
    monkeypatch.setenv("TREG_OWN_KEY_FALLBACK", "false")
    get_settings.cache_clear()
    await _own_key(clients)
    provider = Provider((429, b'{"detail":"slow down"}'), (200, OK))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 429 and provider.keys == ["own"]


async def test_without_treg_key_the_own_key_answer_stands(clients: AsyncClient, monkeypatch):
    await _own_key(clients)
    provider = Provider((402, b'{"detail":"Insufficient balance"}'), (200, OK))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 402 and b"Insufficient balance" in r.content
    assert provider.keys == ["own"]
    # No child was started, so Activity has the own key's row alone.
    assert [row.credential_tier for row in await _rows()] == ["credential"]


async def test_a_crash_on_treg_key_keeps_the_own_key_answer(clients: AsyncClient, platform_on,
                                                            monkeypatch):
    await _own_key(clients)
    provider = Provider((401, b'{"detail":"bad key"}'))

    crashed = []

    async def relay(request, upstream_url, tool, *args, **kwargs):
        if any("platform_setting" in b for b in tool.bindings or []):
            crashed.append(True)
            raise RuntimeError("boom")
        return await provider.relay(request, upstream_url, tool, *args, **kwargs)

    monkeypatch.setattr(call_service, "relay", relay)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 401 and b"bad key" in r.content
    assert crashed == [True]


async def test_an_unbilled_failure_on_treg_key_keeps_the_own_key_answer(
        clients: AsyncClient, platform_on, monkeypatch):
    await _own_key(clients)
    provider = Provider((401, b'{"detail":"bad key"}'), (404, b'{"detail":"no such video"}'))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 401 and b"bad key" in r.content
    assert provider.keys == ["own", "treg"] and await _balance(clients) == before
    assert "x-treg-served-via" not in r.headers


async def test_an_idempotent_retry_replays_the_fallback_answer(clients: AsyncClient, platform_on,
                                                               monkeypatch):
    await _own_key(clients)
    provider = Provider((402, b'{"detail":"Insufficient balance"}'), (200, OK))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    headers = {"Idempotency-Key": "fb-1"}
    first = await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)
    again = await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)
    assert first.status_code == again.status_code == 200 and again.content == OK
    assert again.headers["x-treg-idempotent-replay"] == "true"
    assert again.headers["x-treg-original-cost-micro"] == str(EP_MICRO)
    assert provider.keys == ["own", "treg"]



async def test_a_free_fallback_failure_is_not_replayed(clients: AsyncClient, monkeypatch):
    joa = "justoneapi.x.xiaohongshu-search-note-v2"
    monkeypatch.setenv("TREG_PLATFORM_KEY_JUSTONEAPI", "platform-token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "justoneapi")
    get_settings.cache_clear()
    r = await clients.post("/secrets", json={"name": "justoneapi", "value": OWN_KEY})
    assert r.status_code in (200, 201), r.text
    failed, ok = b'{"code":301,"message":"COLLECT FAILED"}', b'{"code":0,"data":{"items":[]}}'
    bad_key = (401, b'{"detail":"bad key"}')
    provider = Provider(bad_key, (200, failed), bad_key, (200, ok))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    url, headers = f"/call/{joa}?keyword=coffee", {"Idempotency-Key": "fb-free"}
    first = await clients.get(url, headers=headers)
    assert first.content == failed and first.headers["x-treg-upstream-failed"] == "code=301"
    assert first.headers["x-treg-served-via"] == "own-key-fallback"
    assert first.headers["x-treg-cost-micro"] == "0"
    again = await clients.get(url, headers=headers)
    assert "x-treg-idempotent-replay" not in again.headers and again.content == ok
    assert provider.keys == ["own", "treg", "own", "treg"]


async def test_a_held_own_key_goes_straight_to_treg_key(clients: AsyncClient, platform_on,
                                                        monkeypatch):
    monkeypatch.setenv("TREG_OWN_KEY_CREDIT_HOLD_S", "30")
    monkeypatch.setenv("TREG_OWN_KEY_CREDIT_STREAK", "2")
    monkeypatch.setenv("TREG_OWN_KEY_FALLBACK", "false")
    get_settings.cache_clear()
    await _own_key(clients)
    provider = Provider((402, b'{"detail":"Insufficient balance"}'))
    monkeypatch.setattr(call_service, "relay", provider.relay)
    for _ in range(2):
        await clients.get(f"/call/{EP}?aweme_id=7")
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).json()["detail"]["error"] == (
        "own_key_out_of_credit")

    monkeypatch.setenv("TREG_OWN_KEY_FALLBACK", "true")
    get_settings.cache_clear()
    provider.answers = [(200, OK)]
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and r.content == OK
    assert r.headers["x-treg-own-key-status"] == "402"
    assert provider.keys == ["own", "own", "treg"]


async def test_a_post_body_is_sent_again_byte_for_byte(clients: AsyncClient, platform_on,
                                                       monkeypatch):
    from test_marketplace_call import EP_DFS
    r = await clients.post("/secrets", json={"name": "dataforseo", "value": "login:password"})
    assert r.status_code in (200, 201), r.text
    bodies = []
    provider = Provider((401, b'{"status_code":40100}'),
                        (200, b'{"status_code":20000,"tasks":[{"status_code":20000}]}'))

    async def relay(request, *args, **kwargs):
        bodies.append(b"".join([chunk async for chunk in request.body_stream()]))
        return await provider.relay(request, *args, **kwargs)

    monkeypatch.setattr(call_service, "relay", relay)
    r = await clients.post(f"/call/{EP_DFS}", json=[{"target": "x.com"}])
    assert r.status_code == 200 and r.headers["x-treg-served-via"] == "own-key-fallback"
    assert provider.keys == ["own", "treg"]
    assert bodies[0] == bodies[1] == b'[{"target":"x.com"}]'
