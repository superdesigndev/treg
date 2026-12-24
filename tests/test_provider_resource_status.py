"""Team resources that lapse or spend a prepaid balance (team-accounts.md, "Team resources"): a
create row may name its resource from the provider's answer, and the dashboard reads each one's
renewal date and balance live, with the team's own key and no database connection held."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from httpx import AsyncClient
from sqlmodel import select

import scripts.catalog_validate as validator
from treg.application import provider_resources as resources_app
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.domain import provider_resources, team_accounts
from treg.domain.catalog import store as catalog_store
from treg.infra import agentline_accounts, credential_cipher
from treg.infra.db import session_maker
from treg.models import ProviderResource, TeamAccount
from treg.timeutil import utcnow_naive

from test_fishaudio import fishaudio_platform_on  # noqa: F401


def _response(status: int, body: bytes):
    async def stream():
        yield body

    async def close():
        return None

    return UpstreamResponse(status, (), stream(), close)


async def _org_id(clients: AsyncClient) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


# ---- naming a resource from the provider's answer ------------------------------------------------

async def test_a_create_row_can_name_its_resource_from_the_answer(
    clients: AsyncClient, fishaudio_platform_on, monkeypatch,
):
    row = catalog_store.load().by_id["fishaudio.voices.create"]
    monkeypatch.setitem(row, "managed_resource",
                        {**row["managed_resource"], "name_from": {"in": "response", "path": "title"}})

    async def relay(*args, **kwargs):
        return _response(201, b'{"_id":"voice-named","title":"Named by Fish"}')

    monkeypatch.setattr(call_service, "relay", relay)
    response = await clients.post(
        "/call/fishaudio.voices.create",
        data={"type": "tts", "title": "Sent title", "train_mode": "fast", "visibility": "private"},
        files=[("voices", ("voice.wav", b"RIFF-test", "audio/wav"))],
    )
    assert response.status_code == 201, response.text
    async with session_maker() as db:
        saved = (await db.execute(select(ProviderResource).where(
            ProviderResource.upstream_id == "voice-named"))).scalars().one()
    assert saved.display_name == "Named by Fish"


def test_the_validator_takes_a_response_name_only_on_create():
    schema = {"pathParams": {"number_id": {"type": "string"}}}
    create = {"operation": "create", "kind": "number", "id": {"in": "response", "path": "id"},
              "name_from": {"in": "response", "path": "phone_number"}}
    errors: list[str] = []
    validator.check_managed_resource(create, "catalog:test", schema, errors)
    assert errors == []

    errors = []
    validator.check_managed_resource(
        {"operation": "update", "kind": "number", "id": {"in": "pathParams", "name": "number_id"},
         "name_from": {"in": "response", "path": "phone_number"}}, "catalog:test", schema, errors)
    assert any("only managed_resource create may name" in e for e in errors)

    errors = []
    validator.check_managed_resource(
        {**create, "name_from": {"in": "response", "path": " "}}, "catalog:test", schema, errors)
    assert any("non-empty response path" in e for e in errors)


# ---- when a reading needs the team's attention ---------------------------------------------------

NOW = utcnow_naive()


def _reading(**kw) -> provider_resources.Reading:
    base = dict(expires_label="Renews", balance_label="Inbound credit",
                balance_low_below=Decimal("1"), balance_empty_below=Decimal("0.12"),
                balance_empty_text="used up")
    return provider_resources.Reading(**(base | kw))


@pytest.mark.parametrize("reading,expected", [
    (_reading(expires_at=NOW + timedelta(days=20)), []),
    (_reading(expires_at=NOW + timedelta(days=3, hours=1)), [("warn", "Renews in 3 days")]),
    (_reading(expires_at=NOW + timedelta(hours=5)), [("warn", "Renews within a day")]),
    (_reading(expires_at=NOW - timedelta(hours=1), expired_text="Overdue"), [("danger", "Overdue")]),
    (_reading(balance=Decimal("4"), balance_total=Decimal("5")), []),
    (_reading(balance=Decimal("0.50"), balance_total=Decimal("5")), [("warn", "Inbound credit low")]),
    (_reading(balance=Decimal("0.05"), balance_total=Decimal("5")), [("danger", "Inbound credit: used up")]),
    (_reading(balance=Decimal("0"), balance_total=Decimal("0")), []),
])
def test_alerts(reading, expected):
    assert [(a["level"], a["text"]) for a in provider_resources.alerts(reading, NOW)] == expected


# ---- the live status of the team's numbers --------------------------------------------------------

async def _team_numbers(org_id: int, *ids: str, key: str = "TEAM-KEY") -> None:
    sealed = await credential_cipher.seal(key, org_id=org_id)
    async with session_maker() as db:
        db.add(TeamAccount(org_id=org_id, provider="agentline", external_id=f"treg-{org_id}-1",
                           account_ref="sub-1", sealed_key=sealed, status=team_accounts.ACTIVE))
        for upstream_id in ids:
            db.add(ProviderResource(org_id=org_id, provider="agentline", resource_kind="number",
                                    upstream_id=upstream_id, source_call_id="c"))
        await db.commit()


def _number(number_id: str, **kw) -> dict:
    return {"id": number_id, "phone_number": "+12015550100", "status": "active", "released_at": None,
            "renews_at": (NOW + timedelta(days=25)).isoformat() + "+00:00",
            "inbound_cap_usd": 5.0, "inbound_used_usd": 1.0, "inbound_remaining_usd": 4.0} | kw


async def test_each_number_reports_its_renewal_and_inbound_credit(
    clients: AsyncClient, monkeypatch, connections_held_here,
):
    org_id = await _org_id(clients)
    await _team_numbers(org_id, "num_ok", "num_due", "num_dry", "num_edge", "num_gone")
    answers = {
        "num_ok": _number("num_ok"),
        "num_due": _number("num_due", renews_at=(NOW + timedelta(days=2, hours=2)).isoformat() + "Z"),
        "num_dry": _number("num_dry", inbound_remaining_usd=0.05, call_rate_per_minute=0.12),
        "num_edge": _number("num_edge", inbound_remaining_usd=0.119, call_rate_per_minute=0.12),
    }
    seen = []

    async def number(client, team_key, number_id):
        seen.append((team_key, connections_held_here()))
        if number_id not in answers:
            raise agentline_accounts.AccountApiError("number", 404, "not found")
        return answers[number_id]

    monkeypatch.setattr(agentline_accounts, "number", number)
    r = await clients.get(f"/orgs/{org_id}/provider-resources/status")
    assert r.status_code == 200, r.text
    async with session_maker() as db:
        ids = {row.upstream_id: row.id for row in (await db.execute(select(ProviderResource))).scalars()}
    got = {row["id"]: row for row in r.json()}

    ok = got[ids["num_ok"]]
    assert ok["name"] == "+12015550100" and ok["expires_label"] == "Renews"
    assert ok["balance"] == "4.00" and ok["balance_total"] == "5.00" and ok["currency"] == "USD"
    assert ok["alerts"] == [] and ok["error"] is None
    assert [a["level"] for a in got[ids["num_due"]]["alerts"]] == ["warn"]
    assert got[ids["num_dry"]]["alerts"] == [
        {"level": "danger", "text": "Inbound credit: used up, incoming calls are blocked"}]
    edge = got[ids["num_edge"]]
    assert edge["balance"] == "0.12", "shown to the cent"
    assert [a["level"] for a in edge["alerts"]] == ["danger"], "judged on the exact amount, under one minute"
    assert got[ids["num_gone"]] == {"id": ids["num_gone"], "error": "not found at the provider"}
    assert {key for key, _ in seen} == {"TEAM-KEY"}, "read with the team's own key"
    assert {held for _, held in seen} == {0}, "no database connection held while AgentLine answers"


async def test_a_released_number_says_so(clients: AsyncClient, monkeypatch):
    org_id = await _org_id(clients)
    await _team_numbers(org_id, "num_rel")

    async def number(client, team_key, number_id):
        return _number(number_id, status="released", released_at=NOW.isoformat() + "Z")

    monkeypatch.setattr(agentline_accounts, "number", number)
    [row] = (await clients.get(f"/orgs/{org_id}/provider-resources/status")).json()
    assert row["alerts"] == [{"level": "danger", "text": "Released"}] and row["balance"] is None


async def test_without_a_team_account_every_number_reports_an_error(clients: AsyncClient, monkeypatch):
    org_id = await _org_id(clients)
    async with session_maker() as db:
        db.add(ProviderResource(org_id=org_id, provider="agentline", resource_kind="number",
                                upstream_id="num_x", source_call_id="c"))
        await db.commit()

    async def number(*args):
        raise AssertionError("nothing is read without the team's key")

    monkeypatch.setattr(agentline_accounts, "number", number)
    [row] = (await clients.get(f"/orgs/{org_id}/provider-resources/status")).json()
    assert row["error"] == "the team's account there could not be read"


async def test_resources_without_a_status_reader_are_left_out(clients: AsyncClient):
    org_id = await _org_id(clients)
    async with session_maker() as db:
        db.add(ProviderResource(org_id=org_id, provider="fishaudio", resource_kind="voice",
                                upstream_id="voice-1", source_call_id="c"))
        await db.commit()
    r = await clients.get(f"/orgs/{org_id}/provider-resources/status")
    assert r.status_code == 200 and r.json() == []


async def test_another_teams_statuses_are_refused(clients: AsyncClient):
    r = await clients.get(f"/orgs/{await _org_id(clients) + 999}/provider-resources/status")
    assert r.status_code in (403, 404)


def test_a_status_read_uses_the_teams_account_unless_the_provider_is_named_as_shared():
    """Treg's own key is used only where it is named, for ids `providerresource` ties to the team."""
    from treg import oauth_providers
    shared = {provider for provider, _ in resources_app._STATUS_READERS
              if not oauth_providers.get(provider).team_accounts}
    assert shared == resources_app._ON_TREGS_ACCOUNT == {"computesdk"}


# ---- AgentLine's number read ----------------------------------------------------------------------

async def test_agentline_reads_a_number_with_the_team_key():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers["authorization"]))
        if request.url.path.endswith("/num_missing"):
            return httpx.Response(404, json={"detail": "Number not found"})
        return httpx.Response(200, json={"id": "num_1", "renews_at": "2027-01-20T13:22:34+00:00"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await agentline_accounts.number(client, "TEAM", "num_1"))["id"] == "num_1"
        with pytest.raises(agentline_accounts.AccountApiError) as missing:
            await agentline_accounts.number(client, "TEAM", "num_missing")
        with pytest.raises(agentline_accounts.AccountApiError):
            await agentline_accounts.number(client, "TEAM", "../v1/billing")
    assert missing.value.status == 404 and "TEAM" not in str(missing.value)
    assert seen == [("/v1/numbers/num_1", "Bearer TEAM"), ("/v1/numbers/num_missing", "Bearer TEAM")]
