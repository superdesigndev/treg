"""The call gateway's export and the move of a team to it (docs/context/architecture/gateway.md)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import uuid
from datetime import timedelta

import pytest
from botocore.exceptions import EndpointConnectionError
from conftest import funded_user
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
from sqlalchemy import select, update

from treg.application import gateway_export, suppression
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain import gateway, money
from treg.domain import suppression as rules
from treg.infra import credential_cipher
from treg.infra.db import session_maker
from treg.models import CapabilityPin, GatewayTeam, Hold, Membership, Org, Secret, TagBudget, TeamAccount, Tool
from treg.timeutil import utcnow_naive

from test_hub import _publish_live, hub_on  # noqa: F401
from test_marketplace_call import _fake_relay, platform_on  # noqa: F401

ADMIN = {"X-Treg-Token": "gateway-admin"}
GATEWAY = {"Authorization": "Bearer gateway-token"}
PRIVATE = X25519PrivateKey.generate()


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "admin_token", ADMIN["X-Treg-Token"])
    monkeypatch.setattr(s, "gateway_token", "gateway-token")
    monkeypatch.setattr(s, "gateway_public_key", base64.b64encode(PRIVATE.public_key().public_bytes_raw()).decode())
    monkeypatch.setattr(s, "suppression_key", "opt-out-key")


@pytest.fixture
async def team(clients):
    body = await funded_user(clients, "owner@gateway.example", micro=3_000_000)
    async with session_maker() as db:
        balance = (await db.get(Org, body["org_id"])).balance_micro
    return {"org": body["org_id"], "owner": {"X-Treg-Token": body["token"]}, "balance": balance}


async def change(*rows, **moves):
    async with session_maker() as db:
        db.add_all(rows)
        for name, values in moves.items():
            model, where = {"org": (Org, Org.id), "row": (GatewayTeam, GatewayTeam.org_id),
                            "members": (Membership, Membership.org_id)}[name]
            org_id, values = values
            await db.execute(update(model).where(where == org_id).values(**values))
        await db.commit()


async def step(clients, team, name, status=200):
    answer = await clients.post(f"/admin/gateway/teams/{team['org']}/{name}", headers=ADMIN)
    assert answer.status_code == status, answer.text
    return answer.json()


async def move(clients, team):
    await step(clients, team, "begin")
    await change(row=(team["org"], {"started_at": utcnow_naive() - gateway.SETTLE - timedelta(seconds=1)}))
    return await step(clients, team, "finish")


async def export(clients, have=0):
    answer = await clients.get(f"/gateway?have={have}", headers=GATEWAY)
    assert answer.status_code == 200, answer.text
    return answer.json()


def unlock(entry: dict) -> str:
    suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
    info = f"treg-gateway credential {entry['account']} {entry['provider']}".encode()
    return suite.decrypt(base64.b64decode(entry["locked"]), PRIVATE, info=info).decode()


async def own_secret(org_id: int, name: str, value: str, **columns) -> Secret:
    return Secret(org_id=org_id, name=name, value=await credential_cipher.seal(value, org_id=org_id), **columns)


async def test_only_the_gateway_may_ask(clients, monkeypatch):
    assert (await clients.get("/gateway")).status_code == 401
    assert (await clients.get("/gateway", headers={"Authorization": "Bearer no"})).status_code == 401
    monkeypatch.setattr(get_settings(), "gateway_token", "")
    assert (await clients.get("/gateway", headers={"Authorization": "Bearer "})).status_code == 404


async def test_a_team_moves_with_its_balance(clients, team):
    before = await export(clients)
    assert before["accounts"] == [] and before["opt_outs"]["proof"] == rules.keycheck_digest(b"opt-out-key")

    begun = await step(clients, team, "begin")
    assert begun["state"] == "moving"
    moving = await export(clients)
    assert moving["version"] > before["version"] and moving["grants"] == []
    assert "being moved" in moving["accounts"][0]["closed"]
    refused = await clients.get("/call/hunter.people.email.find?domain=a.com", headers=team["owner"])
    assert refused.status_code == 409 and refused.json()["detail"]["error"] == "team_on_gateway"

    # A call that was let in before may still settle.
    assert "wait until" in (await step(clients, team, "finish", 409))["detail"]
    await change(Hold(id="late", org_id=team["org"], amount_micro=5),
                 row=(team["org"], {"started_at": utcnow_naive() - gateway.SETTLE}))
    assert "not settled" in (await step(clients, team, "finish", 409))["detail"]
    async with session_maker() as db:
        await db.delete(await db.get(Hold, "late"))
        await db.commit()

    assert (await step(clients, team, "finish"))["opening_micro"] == team["balance"]
    moved = await export(clients)
    account = moved["accounts"][0]
    assert account == {"id": begun["account"], "name": account["name"], "closed": ""}
    assert [(g["account"], g["amount_micro"]) for g in moved["grants"]] == [(account["id"], team["balance"])]
    await step(clients, team, "cancel", 409)

    # Credit from now on is handed on as it comes, and what was counted is not sent twice.
    async with session_maker() as db:
        await money.grant(db, team["org"], amount_micro=700, once=False)
        await db.commit()
    later = await export(clients)
    assert [g["amount_micro"] for g in later["grants"]] == [team["balance"], 700]
    assert later["grants"][0]["id"] == moved["grants"][0]["id"] and uuid.UUID(later["grants"][1]["id"])


async def test_a_move_can_be_called_off(clients, team):
    await step(clients, team, "begin")
    await step(clients, team, "begin", 409)
    await step(clients, team, "cancel")
    assert (await export(clients))["accounts"] == []
    async with session_maker() as db:
        assert (await db.get(Org, team["org"])).on_gateway is False


async def test_the_version_moves_only_with_the_content(clients, team):
    await move(clients, team)
    version = (await export(clients))["version"]
    same = await clients.get(f"/gateway?have={version}", headers=GATEWAY)
    assert same.status_code == 204
    await change(org=(team["org"], {"suspended": True}))
    assert (await export(clients, version))["version"] == version + 1


async def test_own_credentials_are_locked_for_the_gateway(clients, team):
    org = team["org"]
    await change(await own_secret(org, "old", "OLD", provider="hunter"), await own_secret(org, "new", "KEY-1", provider="hunter"),
                 await own_secret(org, "tomba", "KEY-2"), await own_secret(org, "unrelated", "KEY-3"),
                 TeamAccount(org_id=org, provider="agentline", external_id="x", status="active",
                             sealed_key=await credential_cipher.seal("KEY-4", org_id=org)))
    await move(clients, team)
    # Tomba needs a second part, without which the team's calls would go over to treg's key.
    got = await export(clients)
    assert "tomba" in got["accounts"][0]["closed"]
    extra = await own_secret(org, "tomba-X-Tomba-Secret", "PART")
    await change(extra)
    got = await export(clients)
    assert got["accounts"][0]["closed"] == ""
    plain = {entry["provider"]: unlock(entry) for entry in got["credentials"]}
    assert plain == {"hunter": "KEY-1", "tomba": '{"secret": "KEY-2", "api_secret": "PART"}', "agentline/team": "KEY-4"}
    assert "KEY-" not in str(got)

    # A tool of the team's own at a provider's address, with a credential that nothing names.
    await change(Tool(org_id=org, name="mine", owner="o", base_url="https://api.icypeas.com", host="app.icypeas.com",
                      bindings=[{"secret_id": extra.id, "injector": "env"}]))
    assert "icypeas" in (await export(clients))["accounts"][0]["closed"]


@pytest.mark.parametrize("limit", ["daily_cap", "pin", "budget"])
async def test_a_limit_the_gateway_cannot_keep_closes_the_team(clients, team, limit):
    await move(clients, team)
    org = team["org"]
    await change(TagBudget(org_id=org, dim="customer", val="seen", auto=True))  # a sighting, no limit
    assert (await export(clients))["accounts"][0]["closed"] == ""
    if limit == "daily_cap":
        await change(org=(org, {"daily_cap_micro": 5}))
    else:
        await change(CapabilityPin(org_id=org, capability="people.enrich", provider="hunter") if limit == "pin"
                     else TagBudget(org_id=org, dim="customer", val="a", calls_per_day=0))
    assert "cannot keep" in (await export(clients))["accounts"][0]["closed"]


@pytest.mark.parametrize("stored", ["", "x" * 70_000, "unreadable"])
async def test_a_credential_that_cannot_be_sent_closes_only_its_team(clients, team, stored):
    other = await funded_user(clients, "other@gateway.example")
    await move(clients, team)
    await move(clients, {"org": other["org_id"]})
    broken = await own_secret(team["org"], "hunter", stored)
    if stored == "unreadable":
        broken.value = "not sealed by anybody"
    await change(broken, await own_secret(other["org_id"], "hunter", "FINE"))
    got = await export(clients)
    closed = {account["id"]: account["closed"] for account in got["accounts"]}
    (sent,) = got["credentials"]
    assert unlock(sent) == "FINE" and closed.pop(sent["account"]) == ""
    assert [("hunter" in why) for why in closed.values()] == [True]


async def test_a_team_opens_again_once_its_credential_can_be_read(clients, team, monkeypatch):
    real = credential_cipher.unseal

    async def wrong_key(value, *, org_id):
        raise InvalidToken

    await move(clients, team)
    await change(await own_secret(team["org"], "hunter", "KEY"))
    monkeypatch.setattr(credential_cipher, "unseal", wrong_key)
    closed = await export(clients)
    assert "hunter" in closed["accounts"][0]["closed"]
    have = f"/gateway?have={closed['version']}"
    assert (await clients.get(have, headers=GATEWAY)).status_code == 204
    monkeypatch.setattr(credential_cipher, "unseal", real)
    fixed = (await clients.get(have, headers=GATEWAY)).json()
    assert fixed["version"] > closed["version"] and fixed["accounts"][0]["closed"] == "" and unlock(fixed["credentials"][0]) == "KEY"
    assert (await clients.get(f"/gateway?have={fixed['version']}", headers=GATEWAY)).status_code == 204


async def test_a_tool_that_takes_its_callers_key_counts(clients, team):
    await move(clients, team)
    await change(Tool(org_id=team["org"], name="mine", owner="o", base_url="https://api.tikhub.io", host="api.tikhub.io", bindings=[]))
    assert "tikhub" in (await export(clients))["accounts"][0]["closed"]


async def test_a_key_service_that_is_away_closes_nobody(clients, team, monkeypatch):
    async def away(value, *, org_id):
        raise EndpointConnectionError(endpoint_url="kms")

    await move(clients, team)
    await change(await own_secret(team["org"], "hunter", "KEY"))
    monkeypatch.setattr(credential_cipher, "unseal", away)
    assert (await clients.get("/gateway", headers=GATEWAY)).status_code == 503


@pytest.mark.parametrize(("provider", "host"), [("tikhub", "api.tikhub.io"), ("serper", "scrape.serper.dev")])
async def test_an_own_tool_at_any_host_of_a_provider_counts(clients, team, provider, host):
    org = team["org"]
    await move(clients, team)
    await change(await own_secret(org, "my-key", "KEY"))
    async with session_maker() as db:
        secret = await db.scalar(select(Secret.id).where(Secret.org_id == org))
    await change(Tool(org_id=org, name="mine", owner="o", base_url=f"https://{host}", host=host,
                      bindings=[{"secret_id": secret, "injector": "env"}]))
    assert provider in (await export(clients))["accounts"][0]["closed"]


async def test_what_the_shared_store_said_last_is_sent_while_it_is_away(clients, monkeypatch):
    said = {"rules": [{"capability": "people.enrich"}], "companies": "ab" * 32}

    async def rules_now():
        return said["rules"]

    async def companies_now(kind):
        return said["companies"]

    monkeypatch.setattr(gateway_export.route_rules, "published", rules_now)
    monkeypatch.setattr(gateway_export.segment_lookup, "published", companies_now)
    first = await export(clients)
    assert (first["routing"]["rules"], first["routing"]["companies"]) == (said["rules"], said["companies"])
    said.update(rules=None, companies=None)
    assert (await clients.get(f"/gateway?have={first['version']}", headers=GATEWAY)).status_code == 204
    said.update(rules=[], companies="")
    assert (await export(clients))["routing"]["rules"] == []


async def test_an_export_that_takes_too_long_ends(clients, monkeypatch):
    async def stuck():
        await asyncio.sleep(60)

    monkeypatch.setattr(gateway_export, "_PATIENCE_S", 0.1)
    with monkeypatch.context() as patch:
        patch.setattr(gateway_export.route_rules, "published", stuck)
        assert (await clients.get("/gateway", headers=GATEWAY)).status_code == 503
    monkeypatch.setattr(gateway_export, "_PATIENCE_S", 15)
    await export(clients)


async def test_keys(clients, team):
    made = await clients.post(f"/orgs/{team['org']}/agents", headers=team["owner"], json={"name": "bot"})
    assert made.status_code == 200, made.text
    token = made.json()["token"]
    await move(clients, team)
    keys = (await export(clients))["keys"]
    assert [(k["sha256"], k["closed"]) for k in keys] == [(hashlib.sha256(token.encode()).hexdigest(), "")]
    await change(members=(team["org"], {"tool_access": ["hunter"]}))
    limited = (await export(clients))["keys"]
    assert limited[0]["id"] == keys[0]["id"] and "allowed tools" in limited[0]["closed"]


async def test_the_opt_out_list_goes_along(clients, monkeypatch):
    await suppression.add("email", "jane@acme.com", note="", added_by="t", request_received_at=None)
    digest = rules.digest(b"opt-out-key", "email", "jane@acme.com")
    assert (await export(clients))["opt_outs"]["digests"] == [digest]
    monkeypatch.setattr(get_settings(), "suppression_key", "another")
    assert (await clients.get("/gateway", headers=GATEWAY)).status_code == 503


async def test_a_hub_tool_does_not_run_the_makers_own_tools_here(clients, team, platform_on, hub_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data": {}, "body": [1]}'))
    clients.headers["X-Treg-Token"] = team["owner"]["X-Treg-Token"]
    tool = await _publish_live(clients)
    buyer = {"X-Treg-Token": (await funded_user(clients, "buyer@gateway.example"))["token"]}
    ask = {"json": {"domain": "a.example"}, "headers": buyer}
    before = await clients.post(f"/call/{tool}", **ask)
    assert before.status_code == 200, before.text
    await change(org=(team["org"], {"on_gateway": True}))
    refused = await clients.post(f"/call/{tool}", **ask)
    detail = refused.json()["detail"]
    assert (detail["error"], detail["step"], detail["status"]) == ("hub_step_failed", "rows", 409)
