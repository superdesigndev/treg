"""A resource a team made on treg's key stays on treg's account (proxy-model.md "Own key and a resource
on treg's account"): a catalog call that names one runs on treg's key even when the team has its own
key, whose account does not have it. Every other call still runs on the team's own key."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg import audit
from treg.application import team_accounts as team_accounts_app
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain import provider_resources
from treg.infra.db import session_maker
from treg.models import CallRecord, ProviderResource

from test_marketplace_call import _balance
from test_team_accounts import FakeAccountApi, _org_id

TTS = "fishaudio.tts.s2-1-pro"
MODEL = {"model": "s2.1-pro"}


class Fish:
    """Two accounts, treg's and the team's: each knows only its own voices."""

    def __init__(self) -> None:
        self.voices: dict[str, set[str]] = {"treg": set(), "own": set()}
        self.sent: list[tuple[str, str, str]] = []
        self.own_create_status = 201

    async def relay(self, request, upstream_url, tool, secrets, client, drop_params=None,
                    force_identity=False, before_outbound=None, **_):
        if before_outbound is not None:
            await before_outbound()
        raw = b"".join([chunk async for chunk in request.body_stream()]) if request.has_body else b""
        key = "treg" if any("platform_setting" in b for b in tool.bindings or []) else "own"
        path = upstream_url.split("api.fish.audio", 1)[1]
        self.sent.append((request.method, path, key))
        status, answer = self._answer(request.method, path, raw, key)

        async def _stream():
            yield answer

        async def _close():
            return None

        return UpstreamResponse(status, ((b"content-type", b"application/json"),), _stream(), _close)

    def _answer(self, method: str, path: str, raw: bytes, key: str) -> tuple[int, bytes]:
        if path == "/model":
            if key == "own" and self.own_create_status != 201:
                return self.own_create_status, b'{"message":"no"}'
            self.voices[key].add(f"made-on-{key}")
            return 201, json.dumps({"_id": f"made-on-{key}"}).encode()
        if path == "/v1/tts":
            named = json.loads(raw).get("reference_id") if raw.startswith(b"{") else None
            voices = named if isinstance(named, list) else [named] if named else []
            return (200, b"audio") if set(voices) <= self.voices[key] else (400, b'{"message":"no such voice"}')
        voice = path.rsplit("/", 1)[1]
        if voice not in self.voices[key]:
            return 404, b'{"message":"no such voice"}'
        if method == "DELETE":
            self.voices[key].discard(voice)
        return 200, b"{}"


@pytest.fixture
def fish(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "PLATFORM-FISH-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "fishaudio")
    get_settings.cache_clear()
    upstream = Fish()
    monkeypatch.setattr(call_service, "relay", upstream.relay)
    yield upstream
    get_settings.cache_clear()


async def _create(clients: AsyncClient):
    return await clients.post(
        "/call/fishaudio.voices.create",
        data={"type": "tts", "title": "Narrator", "train_mode": "fast", "visibility": "private"},
        files=[("voices", ("voice.wav", b"RIFF-test", "audio/wav"))])


async def _connect(clients: AsyncClient, how: str) -> None:
    """The two ways a team brings its own key: stored under the provider's name, or a tool."""
    r = await clients.post("/secrets", json={
        "name": "fishaudio" if how == "secret" else "our-fish", "value": "OWN-FISH-KEY"})
    assert r.status_code in (200, 201), r.text
    if how == "tool":
        r = await clients.post("/tools", json={
            "name": "our-fish", "base_url": "https://api.fish.audio", "secret_id": r.json()["id"]})
        assert r.status_code in (200, 201), r.text


async def _row(upstream_id: str) -> ProviderResource | None:
    async with session_maker() as db:
        return (await db.execute(select(ProviderResource).where(
            ProviderResource.upstream_id == upstream_id))).scalars().one_or_none()


@pytest.mark.parametrize("how", ["secret", "tool"])
async def test_a_voice_made_on_tregs_key_is_managed_there_after_the_team_brings_its_own(
        clients: AsyncClient, fish, how):
    assert (await _create(clients)).status_code == 201
    await _connect(clients, how)

    renamed = await clients.patch("/call/fishaudio.voices.update?id=made-on-treg",
                                  json={"title": "Renamed", "visibility": "private"})
    assert renamed.status_code == 200, renamed.text
    assert (await _row("made-on-treg")).display_name == "Renamed"

    deleted = await clients.delete("/call/fishaudio.voices.delete?id=made-on-treg")
    assert deleted.status_code == 200, deleted.text
    assert fish.voices["treg"] == set(), "gone at the provider, not only from the list"
    assert (await _row("made-on-treg")).status == provider_resources.DELETED

    again = await clients.delete("/call/fishaudio.voices.delete?id=made-on-treg")
    assert again.status_code == 404
    assert [key for _, _, key in fish.sent] == ["treg"] * 4


@pytest.mark.parametrize("how", ["secret", "tool"])
async def test_a_paid_use_of_it_is_billed_and_every_other_use_stays_on_the_own_key(
        clients: AsyncClient, fish, how):
    await _create(clients)
    await _connect(clients, how)
    fish.voices["own"].add("team-voice")
    before = await _balance(clients)

    for reference_id in ("team-voice", None):
        body = {"text": "Hello there", **({"reference_id": reference_id} if reference_id else {})}
        r = await clients.post(f"/call/{TTS}", headers=MODEL, json=body)
        assert r.status_code == 200, r.text
        assert fish.sent[-1][2] == "own"
    assert await _balance(clients) == before

    r = await clients.post(f"/call/{TTS}", headers=MODEL,
                           json={"text": "Hello there", "reference_id": ["made-on-treg"]})
    assert r.status_code == 200, r.text
    assert fish.sent[-1][2] == "treg"
    charged = int(r.headers["x-treg-cost-micro"])
    assert charged > 0 and before - await _balance(clients) == charged
    await audit.drain()
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord).where(
            CallRecord.call_ref == r.headers["x-treg-call-id"]))).scalars().one()
    assert row.credential_tier == "platform"


async def test_a_new_voice_is_still_made_on_the_own_key(clients: AsyncClient, fish):
    await _connect(clients, "secret")
    assert (await _create(clients)).json() == {"_id": "made-on-own"}
    assert fish.sent == [("POST", "/model", "own")]
    assert await _row("made-on-own") is None


async def test_a_voice_the_fallback_made_can_be_deleted(clients: AsyncClient, fish):
    """The own-key fallback makes the voice on treg's account, so that is where it is deleted."""
    await _connect(clients, "secret")
    fish.own_create_status = 429
    made = await _create(clients)
    assert made.json() == {"_id": "made-on-treg"}
    assert made.headers["x-treg-served-via"] == "own-key-fallback"

    r = await clients.delete("/call/fishaudio.voices.delete?id=made-on-treg")
    assert r.status_code == 200, r.text
    assert fish.sent[-1] == ("DELETE", "/model/made-on-treg", "treg")


async def test_another_teams_voice_never_reaches_tregs_key(clients: AsyncClient, fish):
    await _create(clients)
    other = (await clients.post("/orgs", json={"name": "Other Fish Team"})).json()
    clients.headers["X-Treg-Token"] = other["token"]
    clients.headers.pop("X-Treg-Org", None)
    await _connect(clients, "secret")

    r = await clients.delete("/call/fishaudio.voices.delete?id=made-on-treg")
    assert r.status_code == 404
    assert fish.sent[-1] == ("DELETE", "/model/made-on-treg", "own")
    assert fish.voices["treg"] == {"made-on-treg"}


async def test_a_body_treg_cannot_read_goes_out_on_the_own_key_as_sent(clients: AsyncClient, fish):
    await _create(clients)
    await _connect(clients, "secret")
    r = await clients.post(f"/call/{TTS}", headers={**MODEL, "content-type": "application/msgpack"},
                           content=b"\x81\xa4text\xa2Hi")
    assert r.status_code == 200, r.text
    assert fish.sent[-1][2] == "own"


async def test_where_treg_no_longer_serves_the_provider_the_own_key_is_used(
        clients: AsyncClient, fish, monkeypatch):
    await _create(clients)
    await _connect(clients, "secret")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    r = await clients.delete("/call/fishaudio.voices.delete?id=made-on-treg")
    assert r.status_code == 404
    assert fish.sent[-1][2] == "own"
    assert (await _row("made-on-treg")).status == provider_resources.ACTIVE


async def test_a_phone_number_on_the_teams_treg_account_is_released_there(clients: AsyncClient, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_AGENTLINE", "PLATFORM-AGENTLINE-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "agentline")
    get_settings.cache_clear()
    monkeypatch.setitem(team_accounts_app._APIS, "agentline", FakeAccountApi())
    sent = []

    async def relay(request, upstream_url, tool, secrets, client, before_outbound=None, **_):
        if before_outbound is not None:
            await before_outbound()
        sent.append((upstream_url.rsplit("/", 2)[1], any(b.get("team_account") for b in tool.bindings)))

        async def _stream():
            yield b"{}"

        async def _close():
            return None

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), _stream(), _close)

    monkeypatch.setattr(call_service, "relay", relay)
    org_id = await _org_id(clients)
    async with session_maker() as db:
        await provider_resources.register(
            db, org_id=org_id, provider="agentline", resource_kind="number", upstream_id="num_treg",
            display_name="+15555550100", created_by="agent", source_call_id="c1")
        await db.commit()
    await clients.post("/secrets", json={"name": "agentline", "value": "OWN-AGENTLINE-KEY"})
    try:
        for number_id in ("num_treg", "num_own"):
            r = await clients.post(f"/call/agentline.numbers.release?number_id={number_id}")
            assert r.status_code == 200, r.text
    finally:
        get_settings.cache_clear()
    assert sent == [("num_treg", True), ("num_own", False)]
    assert (await _row("num_treg")).status == provider_resources.DELETED
