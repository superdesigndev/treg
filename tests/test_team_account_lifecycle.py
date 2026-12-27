"""Team accounts after they open (docs/context/architecture/team-accounts.md): the provider's signed
events about them, and closing the accounts of deleted teams."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlmodel import select, update

from treg import email as email_mod
from treg.application import team_account_events
from treg.application import team_accounts as team_accounts_app
from treg.config import get_settings
from treg.domain import provider_resources, team_accounts
from treg.infra import agentline_accounts
from treg.infra.db import session_maker
from treg.models import ProviderResource, TeamAccount, TeamAccountEvent
from treg.timeutil import utcnow_naive

from test_team_accounts import MAIN_KEY, FakeAccountApi, _org_id, team_accounts_on  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401

SECRET = "events-secret"
URL = "/team-accounts/agentline/events"


@pytest.fixture
def events_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "agentline_events_secret", SECRET)


class Sent(list):
    ok = True
    crash = False


@pytest.fixture
def mail(monkeypatch):
    sent = Sent()

    async def send(to, org_name, event_type, *, phone_number="", inbound_used="", idempotency_key=""):
        if sent.crash:
            raise RuntimeError("the process died mid-send")
        sent.append((to, org_name, event_type, phone_number, inbound_used, idempotency_key))
        return sent.ok

    monkeypatch.setattr(email_mod, "send_team_number_notice", send)
    return sent


def _signed(event: dict) -> tuple[bytes, dict]:
    body = json.dumps(event).encode()
    return body, {"X-Webhook-Signature": hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
                  "Content-Type": "application/json"}


def _event(event_type: str, event_id: str = "rev_1", sub: str = "sub-a", **extra) -> dict:
    return {"event_id": event_id, "event_type": event_type, "created_at": "2026-12-21T00:00:00Z",
            "sub_account_id": sub, "external_id": "treg-1-1", "number_id": "num_1",
            "phone_number": "+12025550123", **extra}


async def _account(org_id: int, *, provider: str = "agentline", account_ref: str = "sub-a",
                   status: str = team_accounts.ACTIVE, external_id: str = "") -> int:
    async with session_maker() as db:
        row = TeamAccount(org_id=org_id, provider=provider, external_id=external_id or f"treg-{org_id}-1",
                          account_ref=account_ref, sealed_key="SEALED" if account_ref else "", status=status)
        db.add(row)
        await db.commit()
        return row.id


async def _post(clients: AsyncClient, event: dict):
    body, headers = _signed(event)
    return await clients.post(URL, content=body, headers=headers)


async def _events() -> list[TeamAccountEvent]:
    async with session_maker() as db:
        return list((await db.execute(select(TeamAccountEvent))).scalars())


# ---- provider events -----------------------------------------------------------------------------

async def test_the_route_is_absent_without_a_secret(clients):
    body, headers = _signed(_event("number.released"))
    assert (await clients.post(URL, content=body, headers=headers)).status_code == 404


async def test_an_unsigned_or_wrongly_signed_event_is_refused(clients, events_on, mail):
    body, headers = _signed(_event("number.released"))
    assert (await clients.post(URL, content=body)).status_code == 401
    r = await clients.post(URL, content=body + b" ", headers=headers)
    assert r.status_code == 401, "the signature covers the raw body"
    assert await _events() == []


async def test_a_released_number_leaves_team_resources_once(clients, events_on, mail):
    org_id = await _org_id(clients)
    await _account(org_id)
    async with session_maker() as db:
        await provider_resources.register(db, org_id=org_id, provider="agentline", resource_kind="number",
                                          upstream_id="num_1", display_name="+12025550123",
                                          created_by="agent", source_call_id="c1")
        await db.commit()

    r = await _post(clients, _event("number.released"))
    assert r.status_code == 200, r.text
    async with session_maker() as db:
        [res] = list((await db.execute(select(ProviderResource))).scalars())
    assert res.status == provider_resources.DELETED
    again = await _post(clients, _event("number.released"))
    assert again.json().get("duplicate") is True
    [ev] = await _events()
    assert ev.org_id == org_id and ev.number_id == "num_1" and mail == []


async def test_a_due_renewal_and_used_up_credit_are_emailed_to_the_owner(clients, events_on, mail):
    org_id = await _org_id(clients)
    await _account(org_id)
    assert (await _post(clients, _event("number.renewal_due"))).status_code == 200
    assert (await _post(clients, _event("number.inbound_cap_exhausted", event_id="rev_2",
                                        inbound_used_usd=0.32))).status_code == 200
    assert [m[2] for m in mail] == ["number.renewal_due", "number.inbound_cap_exhausted"]
    assert mail[0][3] == "+12025550123" and mail[1][4] == "$0.32"
    assert all(ev.emailed_at is not None for ev in await _events())
    await _post(clients, _event("number.renewal_due"))
    assert len(mail) == 2, "a repeated delivery is not emailed again"


async def test_an_email_that_fails_is_tried_again_on_the_next_delivery(clients, events_on, mail, monkeypatch):
    monkeypatch.setattr(get_settings(), "resend_api_key", "re_test")
    org_id = await _org_id(clients)
    await _account(org_id)
    mail.ok = False
    assert (await _post(clients, _event("number.renewal_due"))).status_code == 503
    [ev] = await _events()
    assert ev.emailed_at is None and ev.email_claimed_at is None
    mail.ok = True
    assert (await _post(clients, _event("number.renewal_due"))).status_code == 200
    assert len(mail) == 2 and (await _events())[0].emailed_at is not None
    assert mail[-1][5] == "team-account-event/agentline/rev_1", "Resend dedupes a resend after a crash"


async def test_an_email_lost_between_the_record_and_the_send_goes_out_on_the_next_delivery(
        clients, events_on, mail, monkeypatch):
    org_id = await _org_id(clients)
    await _account(org_id)

    async def die(*a, **kw):
        raise RuntimeError("the process died after the commit")

    with monkeypatch.context() as m:
        m.setattr(team_accounts, "claim_email", die)
        body, headers = _signed(_event("number.renewal_due"))
        with pytest.raises(RuntimeError):
            await team_account_events.receive("agentline", body, headers["X-Webhook-Signature"])
    assert mail == [] and (await _events())[0].emailed_at is None
    r = await _post(clients, _event("number.renewal_due"))
    assert r.status_code == 200 and len(mail) == 1, "the repeat delivery sends the missed email"
    assert (await _post(clients, _event("number.renewal_due"))).json().get("duplicate") is True
    assert len(mail) == 1


async def test_an_email_whose_sender_died_mid_send_goes_out_once_its_claim_runs_out(
        clients, events_on, mail):
    org_id = await _org_id(clients)
    await _account(org_id)
    mail.crash = True
    body, headers = _signed(_event("number.renewal_due"))
    with pytest.raises(RuntimeError):
        await team_account_events.receive("agentline", body, headers["X-Webhook-Signature"])
    mail.crash = False
    r = await _post(clients, _event("number.renewal_due"))
    assert r.status_code == 503 and mail == [], "a live claim: the provider delivers again later"
    async with session_maker() as db:
        await db.execute(update(TeamAccountEvent).values(
            email_claimed_at=utcnow_naive() - team_accounts.EMAIL_CLAIM - timedelta(seconds=1)))
        await db.commit()
    assert (await _post(clients, _event("number.renewal_due"))).status_code == 200
    assert len(mail) == 1


async def test_an_event_for_no_known_account_is_acknowledged(clients, events_on, mail):
    r = await _post(clients, _event("number.renewal_due", sub="sub-unknown"))
    assert r.status_code == 200 and mail == []
    [ev] = await _events()
    assert ev.org_id is None


async def test_a_malformed_signature_header_is_refused_not_an_error(clients, events_on, mail):
    body, _ = _signed(_event("number.released"))
    r = await clients.post(URL, content=body, headers={"X-Webhook-Signature": b"\xff\xfe"})
    assert r.status_code == 401


async def test_an_event_missing_its_id_is_refused(clients, events_on, mail):
    event = _event("number.released")
    del event["event_id"]
    assert (await _post(clients, event)).status_code == 400


# ---- closing the accounts of deleted teams ---------------------------------------------------------

class ClosingApi(FakeAccountApi):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.closed: list[str] = []
        self.already_closed = False
        self.refuse = 0

    async def close(self, client, main_key, account_ref):
        if self.refuse:
            raise agentline_accounts.AccountApiError("close", self.refuse, "boom")
        self.main_keys.append(main_key)
        self.closed.append(account_ref)
        return {"status": "closed"}

    async def create(self, client, main_key, *, external_id, name):
        if self.already_closed:
            raise agentline_accounts.AccountClosed("create", 409, "closed")
        return await super().create(client, main_key, external_id=external_id, name=name)


@pytest.fixture
def closing(team_accounts_on, monkeypatch):
    api = ClosingApi()
    monkeypatch.setitem(team_accounts_app._APIS, "tikhub", api)
    return api


async def _row(row_id: int) -> TeamAccount:
    async with session_maker() as db:
        return await db.get(TeamAccount, row_id)


async def test_a_deleted_teams_account_is_closed_and_its_key_forgotten(clients, closing):
    live = await _account(await _org_id(clients), provider="tikhub", account_ref="sub-live")
    gone = await _account(987_654, provider="tikhub", account_ref="sub-gone")
    result = await team_accounts_app.close_gone(None)
    assert result == {"closed": 1, "failed": 0, "skipped": 0}
    assert closing.closed == ["sub-gone"] and closing.main_keys == [MAIN_KEY]
    row = await _row(gone)
    assert row.status == team_accounts.CLOSED and row.sealed_key == "" and row.closed_at is not None
    assert (await _row(live)).status == team_accounts.ACTIVE, "a live team's account is untouched"
    assert (await team_accounts_app.close_gone(None))["closed"] == 0, "closed once"


async def test_an_account_whose_id_was_never_recorded_is_found_then_closed(clients, closing):
    closing.existing = "sub-found"
    gone = await _account(987_655, provider="tikhub", account_ref="", status=team_accounts.OPENING)
    assert (await team_accounts_app.close_gone(None))["closed"] == 1
    assert closing.created == ["treg-987655-1"] and closing.closed == ["sub-found"]
    assert (await _row(gone)).status == team_accounts.CLOSED


async def test_an_account_already_closed_at_the_provider_is_recorded_closed(clients, closing):
    closing.already_closed = True
    gone = await _account(987_656, provider="tikhub", account_ref="", status=team_accounts.OPENING)
    assert (await team_accounts_app.close_gone(None))["closed"] == 1
    assert closing.closed == [] and (await _row(gone)).status == team_accounts.CLOSED


async def test_a_failed_close_is_retried_on_the_next_run(clients, closing):
    gone = await _account(987_657, provider="tikhub", account_ref="sub-gone")
    closing.refuse = 500
    assert (await team_accounts_app.close_gone(None))["failed"] == 1
    row = await _row(gone)
    assert row.status == team_accounts.CLOSING and row.lease == "" and row.sealed_key
    closing.refuse = 0
    assert (await team_accounts_app.close_gone(None))["closed"] == 1


async def test_an_account_the_provider_no_longer_has_is_recorded_closed(clients, closing):
    gone = await _account(987_658, provider="tikhub", account_ref="sub-purged")
    closing.refuse = 404
    assert (await team_accounts_app.close_gone(None))["closed"] == 1
    assert (await _row(gone)).status == team_accounts.CLOSED


async def test_accounts_that_keep_failing_never_hold_the_others_back(clients, closing):
    stuck = await _account(987_659, provider="tikhub", account_ref="sub-stuck")
    later = await _account(987_660, provider="tikhub", account_ref="sub-later")
    closing.refuse = 500
    assert (await team_accounts_app.close_gone(None, limit=1))["failed"] == 1
    closing.refuse = 0
    assert (await team_accounts_app.close_gone(None, limit=1))["closed"] == 1
    assert (await _row(later)).status == team_accounts.CLOSED
    assert (await _row(stuck)).status == team_accounts.CLOSING, "tried again on a later run"
