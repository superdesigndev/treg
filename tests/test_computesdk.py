"""ComputeSDK sandboxes on treg's key (docs/context/architecture/team-accounts.md, "Team resources"):
one shared account, so a team reaches only the sandboxes it started, pays each one's lifetime when it
starts, and sees when it ends."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlmodel import select

from treg import audit
from treg.application import provider_resources as resources_app
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain import money, provider_resources
from treg.infra import computesdk as computesdk_api
from treg.infra.db import session_maker
from treg.infra.upstream.relay import shared_client_code
from treg.models import CallCharge, CallRecord, LedgerEntry, ProviderResource
from treg.timeutil import utcnow_naive

from conftest import seed_teams
from test_marketplace_call import _balance

TREG_KEY = "PLATFORM-COMPUTESDK-KEY"
OWN_KEY = "org.own-computesdk-key"
RATE = 0.0828  # USD an hour, where these sandboxes land
START = {"size": "small", "timeoutMs": 600_000, "label": "nightly tests"}


def _micro(usd: float) -> int:
    """What a team pays for `usd` of ComputeSDK credit, which costs 5% more to buy."""
    return round(usd * 1.05 * 1_000_000)


class ComputeSDK:
    """Answers as ComputeSDK documents, remembering each sandbox."""

    def __init__(self) -> None:
        self.sandboxes: dict[str, dict] = {}
        self.sent: list[tuple[str, str, object, str]] = []
        self.refuse: tuple[int, dict] | None = None
        self.customers: list[tuple[str, list[str]]] = []

    def _answer(self, method: str, path: str, body: dict) -> tuple[int, dict]:
        parts = path.strip("/").split("/")[3:]
        if parts == ["quote"]:
            return 200, {"quote": {"ok": True, "rateUsd": {"perHour": RATE}, "creditBalanceUsd": 24.5,
                                   "topUpPath": "/billing"}}
        if not parts and body.get("dryRun"):
            return 200, {"dryRun": True, "plan": {"ok": True, "creditBalanceUsd": 24.5, "topUpPath": "/billing",
                                                  "walk": []}}
        if not parts:
            sandbox_id = f"sbx_{len(self.sandboxes) + 1}"
            self.sandboxes[sandbox_id] = {
                "id": sandbox_id, "label": body.get("label"), "status": "running", "provider": "e2b",
                "timeoutMs": body.get("timeoutMs"), "destroyedAt": None, "pausedMs": 0,
                "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "actor": {"kind": "api-key", "email": "account@example.com", "apiKeyName": "treg"},
                "placement": {"source": "house", "size": body.get("size"),
                              "box": {"resources": {"cpus": 1, "memoryMb": 2048}},
                              "rateUsd": {"perHour": RATE}},
                "capabilities": {"pause": True, "extend": True}}
            return 201, {"sandbox": self.sandboxes[sandbox_id], "next": {}}
        sandbox = self.sandboxes.get(parts[0])
        if sandbox is None:
            return 404, {"error": "Sandbox not found", "code": "not_found"}
        if parts[1:] == ["extend"]:
            added = max(0, body["timeoutMs"] - sandbox["timeoutMs"])
            sandbox["timeoutMs"] += added
            return 200, {"sandbox": sandbox, "hold": {"addedUsd": added / 3_600_000 * RATE, "heldUsd": 1}}
        if parts[1:] == ["commands"]:
            return 200, {"exitCode": 0, "stdout": "2\n", "stderr": ""}
        if method == "DELETE":
            sandbox.update(status="destroyed",
                           destroyedAt=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        return 200, {"sandbox": sandbox}

    async def relay(self, request, upstream_url, tool, secrets, client, drop_params=None,
                    force_identity=False, before_outbound=None, **_):
        if before_outbound is not None:
            await before_outbound()
        raw = b"".join([chunk async for chunk in request.body_stream()]) if request.has_body else b""
        body = json.loads(raw) if raw else {}
        key = "treg" if any("platform_setting" in b for b in tool.bindings or []) else "own"
        path = httpx.URL(upstream_url).path
        self.sent.append((request.method, path, body, key))
        self.customers.append((request.method, [v.decode() for k, v in request.raw_headers
                                                if k.lower() == b"x-computesdk-customer"]))
        status, answer = self.refuse or self._answer(request.method, path, body)

        async def _stream():
            yield json.dumps(answer).encode()

        async def _close():
            return None

        return UpstreamResponse(status, ((b"content-type", b"application/json"),), _stream(), _close)


@pytest.fixture
def computesdk(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_COMPUTESDK", TREG_KEY)
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "computesdk")
    get_settings.cache_clear()
    upstream = ComputeSDK()
    monkeypatch.setattr(call_service, "relay", upstream.relay)
    yield upstream
    get_settings.cache_clear()


async def _org_id(clients: AsyncClient) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _start(clients: AsyncClient, **over) -> str:
    r = await clients.post("/call/computesdk.sandboxes.create", json={**START, **over})
    assert r.status_code == 201, r.text
    return r.json()["sandbox"]["id"]


async def _listed(clients: AsyncClient, query: str = "") -> list[dict]:
    await audit.drain()
    r = await clients.get(f"/orgs/{await _org_id(clients)}/provider-resources?source=platform{query}")
    assert r.status_code == 200, r.text
    return r.json()


async def _set(upstream_id: str, **values) -> None:
    async with session_maker() as db:
        row = (await db.execute(select(ProviderResource).where(
            ProviderResource.upstream_id == upstream_id))).scalars().one()
        for name, value in values.items():
            setattr(row, name, value)
        await db.commit()


# ---- starting one --------------------------------------------------------------------------------

async def test_a_start_bills_the_lifetime_at_the_rate_it_landed_on_and_lists_the_sandbox(
        clients: AsyncClient, computesdk):
    before = await _balance(clients)
    r = await clients.post("/call/computesdk.sandboxes.create", json=START)
    assert r.status_code == 201, r.text
    paid = _micro(RATE / 6)
    assert before - await _balance(clients) == paid
    assert "actor" not in r.json()["sandbox"], "who treg's account is stays out of the answer"
    assert computesdk.sent == [("POST", "/api/v1/sandboxes", START, "treg")]

    [row] = await _listed(clients)
    assert (row["provider"], row["kind"], row["upstream_id"], row["display_name"], row["status"]) == (
        "computesdk", "sandbox", "sbx_1", "nightly tests", "active")
    assert row["state"] == "running" and 590 < row["seconds_left"] <= 600
    assert row["paid_micro"] == paid
    assert row["details"] == {"runs_on": "e2b", "size": "small", "cpus": 1, "memory_mb": 2048,
                              "lifetime_ms": 600_000, "extendable": True}


@pytest.mark.parametrize("body", [
    {"size": "small"},
    {**START, "size": "2xlarge"},
    {**START, "timeoutMs": 86_400_000},
    {**START, "modules": ["sub-sandboxes"]},
    {**START, "secrets": ["OPENAI_API_KEY"]},
    {**START, "dryRun": True},
])
async def test_a_start_outside_tregs_limits_is_refused_unsent_and_free(clients, computesdk, body):
    before = await _balance(clients)
    r = await clients.post("/call/computesdk.sandboxes.create", json=body)
    assert r.status_code == 400, r.text
    assert computesdk.sent == [] and await _balance(clients) == before


async def test_a_refused_start_is_free_and_lists_nothing(clients: AsyncClient, computesdk):
    computesdk.refuse = (409, {"error": "No capacity", "code": "no_market_capacity"})
    before = await _balance(clients)
    r = await clients.post("/call/computesdk.sandboxes.create", json=START)
    assert r.status_code == 409 and await _balance(clients) == before
    assert await _listed(clients, "&include_ended=true") == []


async def test_a_quote_and_a_dry_run_hide_tregs_balance(clients: AsyncClient, computesdk):
    quote = await clients.get("/call/computesdk.sandboxes.quote?size=small&timeoutMs=600000")
    assert quote.status_code == 200 and quote.json() == {"quote": {"ok": True, "rateUsd": {"perHour": RATE}}}
    plan = await clients.post("/call/computesdk.sandboxes.plan",
                              json={"dryRun": True, "size": "small", "timeoutMs": 600_000})
    assert plan.status_code == 200 and plan.json() == {"dryRun": True, "plan": {"ok": True, "walk": []}}


@pytest.mark.parametrize("own_key", [False, True])
@pytest.mark.parametrize("dry_run", [{}, {"dryRun": False}, {"dryRun": "true"}])
async def test_a_plan_never_starts_a_sandbox(clients: AsyncClient, computesdk, own_key, dry_run):
    """ComputeSDK takes both on one path: without `dryRun: true` the free row would be a real start."""
    if own_key:
        await _own_key(clients)
    r = await clients.post("/call/computesdk.sandboxes.plan", json={"size": "small", "timeoutMs": 600_000, **dry_run})
    assert r.status_code == 400, r.text
    assert computesdk.sent == []


# ---- working in it -------------------------------------------------------------------------------

async def test_a_team_works_only_in_its_own_sandboxes(clients: AsyncClient, computesdk):
    mine = await _start(clients)
    before = await _balance(clients)
    ran = await clients.post(f"/call/computesdk.sandboxes.commands.run?id={mine}", json={"command": "echo 2"})
    assert ran.status_code == 200 and ran.json()["stdout"] == "2\n"
    assert await _balance(clients) == before, "commands are free"

    theirs = "sbx_of_another_team"
    await seed_teams(990)
    async with session_maker() as db:
        await provider_resources.register(
            db, org_id=990, provider="computesdk", resource_kind="sandbox", upstream_id=theirs,
            display_name="", created_by="", source_call_id="c")
        await db.commit()
    sent = len(computesdk.sent)
    for sandbox_id in (theirs, "sbx_nobody_made"):
        for method, tool, body in (("POST", "sandboxes.commands.run", {"command": "env"}),
                                   ("GET", "sandboxes.get", None), ("DELETE", "sandboxes.destroy", None),
                                   ("POST", "sandboxes.extend", {"timeoutMs": 1_200_000})):
            r = await clients.request(method, f"/call/computesdk.{tool}?id={sandbox_id}", json=body)
            assert r.status_code == 403, (tool, r.text)
    assert len(computesdk.sent) == sent, "nothing about another team's sandbox reaches ComputeSDK"


async def test_the_accounts_own_lists_need_the_teams_own_key(clients: AsyncClient, computesdk):
    for tool in ("sandboxes.list", "sandboxes.costs"):
        r = await clients.get(f"/call/computesdk.{tool}")
        assert r.status_code >= 400, r.text
    assert computesdk.sent == []


async def test_more_time_is_billed_as_added_and_moves_the_end(clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    [first] = await _listed(clients)
    before = await _balance(clients)
    r = await clients.post(f"/call/computesdk.sandboxes.extend?id={sandbox_id}", json={"timeoutMs": 1_800_000})
    assert r.status_code == 200, r.text
    added = _micro(RATE / 3)
    assert before - await _balance(clients) == added
    [row] = await _listed(clients)
    assert row["details"]["lifetime_ms"] == 1_800_000 and row["seconds_left"] > 1_700
    assert row["paid_micro"] == first["paid_micro"] + added
    assert "calls" not in row["details"]

    too_long = await clients.post(f"/call/computesdk.sandboxes.extend?id={sandbox_id}",
                                  json={"timeoutMs": 14_400_001})
    assert too_long.status_code == 400, too_long.text


async def test_what_was_paid_outlives_the_call_records(clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    r = await clients.post(f"/call/computesdk.sandboxes.extend?id={sandbox_id}", json={"timeoutMs": 1_800_000})
    assert r.status_code == 200, r.text
    r = await clients.post(f"/call/computesdk.sandboxes.extend?id={sandbox_id}", json={"timeoutMs": 1_800_000})
    assert r.status_code == 200, "adds no time, so it costs nothing"
    await audit.drain()
    async with session_maker() as db:
        await db.execute(delete(CallRecord))
        await db.commit()
    [row] = await _listed(clients)
    assert row["paid_micro"] == _micro(RATE / 6) + _micro(RATE / 3)


async def test_a_charge_on_record_nowhere_leaves_the_sum_unknown(clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    await _set(sandbox_id, source_call_id="0" * 32)
    [row] = await _listed(clients)
    assert row["paid_micro"] is None


async def test_what_a_call_cost_is_known_queued_settled_or_released(clients: AsyncClient):
    org_id = await _org_id(clients)
    await seed_teams(991)
    async with session_maker() as db:
        db.add_all([CallCharge(call_id=ref, org_id=org, amount_micro=amount) for ref, org, amount in (
            ("queued", org_id, 7), ("theirs", 991, 9))])
        db.add_all([LedgerEntry(id=f"{ref}-{kind}", org_id=org, kind=kind, amount_micro=amount, call_id=ref)
                    for ref, org, kind, amount in (
                        ("settled", org_id, "reserve", -5), ("settled", org_id, "settle", -3),
                        ("released", org_id, "reserve", -5), ("released", org_id, "release", 5),
                        ("open", org_id, "reserve", -5), ("theirs", 991, "settle", -9))])
        await db.flush()
        assert await money.charged_micro(
            db, org_id, ["queued", "settled", "released", "open", "theirs", "unknown"]) == {
                "queued": 7, "settled": 3, "released": 0}
        await db.rollback()


# ---- when it is over -----------------------------------------------------------------------------

async def test_a_destroyed_sandbox_leaves_the_list_and_cannot_be_used(clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    before = await _balance(clients)
    assert (await clients.delete(f"/call/computesdk.sandboxes.destroy?id={sandbox_id}")).status_code == 200
    assert await _balance(clients) == before, "nothing is charged, and nothing is given back"
    assert await _listed(clients) == []
    [row] = await _listed(clients, "&include_ended=true")
    assert (row["state"], row["seconds_left"], row["status"]) == ("ended", 0, "deleted")
    r = await clients.post(f"/call/computesdk.sandboxes.commands.run?id={sandbox_id}", json={"command": "ls"})
    assert r.status_code == 403


async def test_a_sandbox_past_its_lifetime_is_over_without_anyone_saying_so(clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    await _set(sandbox_id, expires_at=utcnow_naive() - timedelta(minutes=5))
    assert await _listed(clients) == []
    [row] = await _listed(clients, "&include_ended=true")
    assert row["state"] == "ended" and row["status"] == "active"


async def test_a_read_that_finds_it_destroyed_ends_it(clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    computesdk.sandboxes[sandbox_id].update(status="destroyed", destroyedAt="2026-01-01T00:00:00Z")
    assert (await clients.get(f"/call/computesdk.sandboxes.get?id={sandbox_id}")).status_code == 200
    assert await _listed(clients) == []


async def test_the_live_status_uses_tregs_key_and_is_remembered(clients: AsyncClient, computesdk, monkeypatch):
    first, second = await _start(clients), await _start(clients)
    computesdk.sandboxes[second].update(status="destroyed", destroyedAt=computesdk.sandboxes[second]["createdAt"])
    keys = []

    async def read(_client, key, sandbox_id, _client_code):
        keys.append(key)
        return {"sandbox": computesdk.sandboxes[sandbox_id]}

    monkeypatch.setattr(computesdk_api, "sandbox", read)
    r = await clients.get(f"/orgs/{await _org_id(clients)}/provider-resources/status")
    assert r.status_code == 200, r.text
    ended = {row["ended"] for row in r.json()}
    assert ended == {True, False} and keys == [TREG_KEY, TREG_KEY]
    assert all(row["expires_label"] == "Ends" and row["alerts"] == [] for row in r.json()), \
        "a sandbox running out is what was paid for, not a warning"
    assert TREG_KEY not in r.text and "account@example.com" not in r.text
    assert [row["upstream_id"] for row in await _listed(clients)] == [first]


async def test_a_status_that_cannot_be_read_says_so_and_changes_nothing(clients, computesdk, monkeypatch):
    await _start(clients)

    async def read(_client, _key, _sandbox_id, _client_code):
        raise computesdk_api.SandboxReadError(503)

    monkeypatch.setattr(computesdk_api, "sandbox", read)
    [row] = (await clients.get(f"/orgs/{await _org_id(clients)}/provider-resources/status")).json()
    assert row["error"] == "the provider did not answer"
    assert len(await _listed(clients)) == 1


# ---- whose sandbox it is, as ComputeSDK sees it ----------------------------------------------------

@pytest.fixture
def client_codes(monkeypatch, computesdk):
    monkeypatch.setenv("TREG_CLIENT_ID_SECRET", "test-secret")
    get_settings.cache_clear()


async def test_every_call_on_tregs_key_names_the_team_and_an_own_key_names_none(
        clients: AsyncClient, computesdk, client_codes):
    code = shared_client_code("test-secret", "computesdk", await _org_id(clients))
    forged = {"X-ComputeSDK-Customer": "another-team"}
    r = await clients.post("/call/computesdk.sandboxes.create", json=START, headers=forged)
    assert r.status_code == 201, r.text
    at = f"?id={r.json()['sandbox']['id']}"
    assert (await clients.get(f"/call/computesdk.sandboxes.get{at}", headers=forged)).status_code == 200
    assert (await clients.delete(f"/call/computesdk.sandboxes.destroy{at}")).status_code == 200
    assert computesdk.customers == [("POST", [code]), ("GET", [code]), ("DELETE", [code])]

    await _own_key(clients)
    assert (await clients.post("/call/computesdk.sandboxes.create", json=START)).status_code == 201
    assert computesdk.customers[-1] == ("POST", [])


async def test_the_live_status_names_the_team(clients: AsyncClient, computesdk, client_codes):
    sandbox_id = await _start(clients)
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.path, request.headers["authorization"],
                      request.headers.get("x-computesdk-customer")))
        return httpx.Response(200, json={"sandbox": computesdk.sandboxes[sandbox_id]})

    org_id = await _org_id(clients)
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as upstream:
        [status] = await resources_app.statuses_for_caller(SimpleNamespace(org_id=org_id), upstream_client=upstream)
    assert status["error"] is None
    assert asked == [(f"/api/v1/sandboxes/{sandbox_id}", f"Bearer {TREG_KEY}",
                      shared_client_code("test-secret", "computesdk", org_id))]


async def test_a_sandbox_treg_could_not_record_is_destroyed_in_the_teams_name(
        clients: AsyncClient, computesdk, client_codes, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("the row could not be written")

    monkeypatch.setattr(provider_resources, "register", broken)
    r = await clients.post("/call/computesdk.sandboxes.create", json=START)
    assert r.status_code == 502, r.text
    code = shared_client_code("test-secret", "computesdk", await _org_id(clients))
    assert computesdk.customers == [("POST", [code]), ("DELETE", [code])]
    assert computesdk.sandboxes["sbx_1"]["status"] == "destroyed"


# ---- a team's own key ----------------------------------------------------------------------------

async def _own_key(clients: AsyncClient) -> None:
    r = await clients.post("/secrets", json={"name": "computesdk", "value": OWN_KEY})
    assert r.status_code in (200, 201), r.text


async def test_an_own_key_takes_every_field_free_and_unlisted(clients: AsyncClient, computesdk):
    await _own_key(clients)
    before = await _balance(clients)
    body = {"size": "2xlarge", "template": "python", "secrets": ["OPENAI_API_KEY"], "timeoutMs": 86_400_000}
    r = await clients.post("/call/computesdk.sandboxes.create", json=body)
    assert r.status_code == 201, r.text
    assert r.json()["sandbox"]["actor"], "an own key's answer is relayed whole"
    assert computesdk.sent == [("POST", "/api/v1/sandboxes", body, "own")]
    assert await _balance(clients) == before and await _listed(clients) == []


async def test_a_sandbox_on_tregs_key_is_managed_there_after_the_team_brings_its_own(
        clients: AsyncClient, computesdk):
    sandbox_id = await _start(clients)
    await _own_key(clients)
    before, at = await _balance(clients), f"?id={sandbox_id}"

    ran = await clients.post(f"/call/computesdk.sandboxes.commands.run{at}", json={"command": "nproc"})
    longer = await clients.post(f"/call/computesdk.sandboxes.extend{at}", json={"timeoutMs": 1_200_000})
    assert (ran.status_code, longer.status_code) == (200, 200), ran.text + longer.text
    assert before - await _balance(clients) == _micro(RATE / 6), "the ten minutes added"

    ended = await clients.delete(f"/call/computesdk.sandboxes.destroy{at}")
    assert ended.status_code == 200, ended.text
    assert computesdk.sandboxes[sandbox_id]["status"] == "destroyed" and await _listed(clients) == []
    assert [key for *_, key in computesdk.sent] == ["treg"] * 4


@pytest.mark.parametrize("status", [401, 402, 429])
async def test_a_start_an_own_key_fails_is_never_made_on_tregs_account(clients, computesdk, status):
    """treg's key takes the whole lifetime at the start, which a team with its own key did not choose."""
    await _own_key(clients)
    computesdk.refuse = (status, {"error": "no", "code": "insufficient_credits"})
    r = await clients.post("/call/computesdk.sandboxes.create", json=START)
    assert r.status_code == status and [key for *_, key in computesdk.sent] == ["own"]


# ---- every other kind of resource ----------------------------------------------------------------

async def test_a_resource_without_a_lifetime_reads_as_it_always_has(clients: AsyncClient):
    async with session_maker() as db:
        await provider_resources.register(
            db, org_id=await _org_id(clients), provider="fishaudio", resource_kind="voice",
            upstream_id="voice-1", display_name="Ada", created_by="me", source_call_id="c")
        await db.commit()
    for query in ("", "&include_ended=true"):
        [row] = await _listed(clients, query)
        assert set(row) == {"id", "provider", "kind", "upstream_id", "display_name", "created_by",
                            "source_call_id", "status", "created_at", "updated_at", "deleted_at"}
    assert resources_app.status_reader("fishaudio", "voice") is None
