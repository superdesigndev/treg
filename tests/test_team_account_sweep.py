"""The hourly team accounts sweep (docs/context/architecture/team-accounts.md, "The sweep"): the
provider's test event, the catch-up of events it gave up delivering, the retention of recorded
events, and the one failure the run reports to the scheduler."""

from __future__ import annotations

import argparse
from datetime import timedelta

import httpx
import pytest
from sqlmodel import select

from treg import worker
from treg.application import provider_resources as provider_resources_app
from treg.application import team_account_events, team_account_sweep
from treg.application import team_accounts as team_accounts_app
from treg.domain import provider_resources, team_accounts
from treg.infra import agentline_accounts
from treg.infra.db import session_maker
from treg.models import TeamAccount, TeamAccountEvent
from treg.timeutil import utcnow_naive

from test_team_account_lifecycle import (  # noqa: F401
    ClosingApi, _account, _event, _org_id, _post, _row, _signed, closing, events_on, mail)
from test_team_accounts import team_accounts_on  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401

URL = "/team-accounts/agentline/events"
NOW = utcnow_naive()


def _iso(when) -> str:
    return when.isoformat() + "Z"


async def _events() -> list[TeamAccountEvent]:
    async with session_maker() as db:
        return list((await db.execute(select(TeamAccountEvent))).scalars())


# ---- the provider's test event -------------------------------------------------------------------

async def test_the_providers_test_event_is_answered_and_nothing_else(clients, events_on, mail):
    test = {"event_id": "evt_test", "event_type": "webhook.test", "test": True,
            "created_at": _iso(NOW)}
    r = await _post(clients, test)
    assert r.status_code == 200 and r.json() == {"received": True, "test": True}
    assert await _events() == [] and mail == [], "nothing stored, nothing emailed"
    body, headers = _signed(test)
    r = await clients.post(URL, content=body, headers={**headers, "X-Webhook-Signature": "0" * 64})
    assert r.status_code == 401, "the signature is still checked"


# ---- catching up events the provider gave up delivering ------------------------------------------

class EventsApi:
    """The provider's event list, newest first, `per_page` at a time."""

    def __init__(self, events: list[dict], per_page: int = 100) -> None:
        self.all = events
        self.pages: list[int] = []

    async def events(self, client, main_key, *, limit, offset):
        self.pages.append(offset)
        return self.all[offset:offset + limit]


def _listed(event_type: str, event_id: str, *, ago: timedelta = timedelta(hours=3),
            delivered: bool = False, retrying: bool = False, **extra) -> dict:
    return _event(event_type, event_id, created_at=_iso(NOW - ago), delivery={
        "delivered_at": _iso(NOW) if delivered else None, "attempts": 9,
        "last_status": 200 if delivered else 503, "last_error": None if delivered else "HTTP 503",
        "next_attempt_at": _iso(NOW + timedelta(hours=1)) if retrying else None}, **extra)


async def test_events_the_provider_gave_up_on_are_applied_once(clients, events_on, mail):
    org_id = await _org_id(clients)
    await _account(org_id)
    # Delivered by the webhook already: the catch-up must not apply it twice.
    assert (await _post(clients, _event("number.inbound_cap_exhausted", "evt_hooked"))).status_code == 200
    api = EventsApi([
        _listed("number.inbound_cap_exhausted", "evt_hooked"),
        _listed("number.inbound_cap_exhausted", "evt_lost"),
        _listed("number.released", "evt_still_retrying", retrying=True),
        _listed("number.released", "evt_delivered", delivered=True),
        _listed("webhook.test", "evt_test"),
        _listed("number.inbound_cap_exhausted", "evt_too_old", ago=timedelta(days=3)),
    ])
    out = await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW)
    assert out == {"applied": 1, "failed": 0}
    assert sorted(e.event_id for e in await _events()) == ["evt_hooked", "evt_lost"]
    assert [m[5] for m in mail] == ["team-account-event/agentline/evt_hooked",
                                    "team-account-event/agentline/evt_lost"], "one email per event"
    out = await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW)
    assert out == {"applied": 0, "failed": 0}, "a second run finds nothing new"


async def test_an_email_that_failed_is_sent_by_a_later_run_once(clients, events_on, mail, monkeypatch):
    monkeypatch.setattr(team_accounts_app.get_settings(), "resend_api_key", "re_test")
    await _account(await _org_id(clients))
    api = EventsApi([_listed("number.inbound_cap_exhausted", "evt_unsent")])
    mail.ok = False
    assert await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW) == {
        "applied": 0, "failed": 1}
    [row] = await _events()
    assert row.emailed_at is None and len(mail) == 1, "recorded, its email not sent"
    mail.ok = True
    assert await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW) == {
        "applied": 1, "failed": 0}
    assert len(mail) == 2 and (await _events())[0].emailed_at is not None, "the next run sends it"
    assert await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW) == {
        "applied": 0, "failed": 0}
    assert len(mail) == 2, "and no run sends it again"


async def test_a_late_notice_owed_from_an_earlier_run_is_still_checked(
        clients, events_on, mail, number_state, monkeypatch):
    monkeypatch.setattr(team_accounts_app.get_settings(), "resend_api_key", "re_test")
    await _account(await _org_id(clients))
    api = EventsApi([_listed("number.renewal_due", "evt_due", ago=timedelta(hours=20))])
    number_state["reading"] = provider_resources.Reading(expires_at=NOW + timedelta(days=1))
    mail.ok = False
    assert (await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW))["failed"] == 1
    number_state["reading"] = provider_resources.Reading(expires_at=NOW + timedelta(days=31))
    mail.ok = True
    await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW)
    assert len(mail) == 1, "renewed since the first try: not sent"


async def test_an_unexpected_error_in_one_event_does_not_stop_the_others(
        clients, events_on, mail, number_state):
    await _account(await _org_id(clients))
    number_state["error"] = RuntimeError("bug")
    api = EventsApi([_listed("number.renewal_due", "evt_due", ago=timedelta(hours=20)),
                     _listed("number.inbound_cap_exhausted", "evt_fine")])
    assert await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW) == {
        "applied": 1, "failed": 1}
    number_state["error"] = None
    number_state["reading"] = provider_resources.Reading(expires_at=NOW + timedelta(days=1))
    assert await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW) == {
        "applied": 1, "failed": 0}, "the next run finishes it"
    assert sorted(m[2] for m in mail) == ["number.inbound_cap_exhausted", "number.renewal_due"]


async def test_the_catch_up_reads_pages_only_back_to_its_window(clients, events_on, mail):
    recent = [_listed("number.released", f"evt_{i}", delivered=True) for i in range(100)]
    old = [_listed("number.released", f"old_{i}", ago=timedelta(days=5)) for i in range(150)]
    api = EventsApi(recent + old)
    await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW)
    assert api.pages == [0, 100], "stops at the first page reaching past the window"


async def test_an_event_that_cannot_be_applied_does_not_stop_the_others(clients, events_on, mail):
    await _account(await _org_id(clients))
    broken = _listed("number.released", "evt_broken")
    del broken["sub_account_id"]
    api = EventsApi([broken, _listed("number.inbound_cap_exhausted", "evt_fine")])
    assert await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW) == {
        "applied": 1, "failed": 1}


@pytest.fixture
def number_state(monkeypatch):
    """The live number reader the late renewal notice consults."""
    state = {"reading": None, "error": None}

    async def key_for(org_id, provider, client, *, may_open):
        return "TEAM-KEY"

    async def reader(client, key, number_id):
        if state["error"] is not None:
            raise state["error"]
        return state["reading"]

    monkeypatch.setattr(team_accounts_app, "key_for", key_for)
    monkeypatch.setattr(provider_resources_app, "status_reader", lambda provider, kind: reader)
    return state


@pytest.mark.parametrize("reading,error,emailed", [
    (provider_resources.Reading(expires_at=NOW + timedelta(days=1)), None, True),
    (provider_resources.Reading(expires_at=NOW + timedelta(days=31)), None, False),
    (provider_resources.Reading(ended=True), None, False),
    (None, agentline_accounts.AccountApiError("number", 404, "gone"), False),
    (None, agentline_accounts.AccountApiError("number", 503, "down"), True),
], ids=["still-due", "renewed", "released", "number-gone", "unreadable"])
async def test_a_late_renewal_notice_goes_only_to_a_number_still_due(
        clients, events_on, mail, number_state, reading, error, emailed):
    await _account(await _org_id(clients))
    number_state["reading"], number_state["error"] = reading, error
    api = EventsApi([_listed("number.renewal_due", "evt_due", ago=timedelta(hours=20))])
    assert (await team_account_events.catch_up("agentline", api, "MAIN", None, now=NOW))["applied"] == 1
    assert [m[2] for m in mail] == (["number.renewal_due"] if emailed else [])
    [row] = await _events()
    assert (row.emailed_at is not None) is emailed


# ---- keeping recorded events thirty days ---------------------------------------------------------

async def test_events_past_thirty_days_are_deleted_in_small_batches(clients, monkeypatch):
    async with session_maker() as db:
        for i in range(25):
            db.add(TeamAccountEvent(provider="agentline", event_id=f"old_{i}", event_type="x",
                                    received_at=NOW - timedelta(days=31)))
        db.add(TeamAccountEvent(provider="agentline", event_id="kept", event_type="x",
                                received_at=NOW - timedelta(days=29)))
        await db.commit()
    batches = []
    real = team_accounts.delete_events_before

    async def counted(db, before, *, limit):
        done = await real(db, before, limit=limit)
        batches.append(done)
        return done

    monkeypatch.setattr(team_account_sweep, "_DELETE_BATCH", 10)
    monkeypatch.setattr(team_accounts, "delete_events_before", counted)
    assert await team_account_sweep._delete_old_events() == {"deleted": 25}
    assert batches == [10, 10, 5]
    assert [e.event_id for e in await _events()] == ["kept"]


def test_events_are_kept_longer_than_the_catch_up_looks_back():
    assert team_account_sweep.KEEP_EVENTS > team_account_events.CATCH_UP * 7


# ---- the one failure the run reports ------------------------------------------------------------

async def test_a_close_failing_for_a_day_fails_the_run_and_one_failing_an_hour_does_not(
        clients, closing):
    stuck = await _account(987_670, provider="tikhub", account_ref="sub-stuck")
    closing.refuse = 500
    result = await team_account_sweep.sweep(None)
    assert result["close"]["failed"] == 1 and result["failing_closes"] == 0
    assert not team_account_sweep.failed(result), "one failed hour is not an alert"
    first = (await _row(stuck)).close_started_at
    assert first is not None
    result = await team_account_sweep.sweep(None)
    assert (await _row(stuck)).close_started_at == first, "the first attempt's time is kept"

    async with session_maker() as db:
        row = await db.get(TeamAccount, stuck)
        row.close_started_at = NOW - timedelta(days=1, minutes=5)
        await db.commit()
    result = await team_account_sweep.sweep(None)
    assert result["failing_closes"] == 1 and team_account_sweep.failed(result)

    closing.refuse = 0
    result = await team_account_sweep.sweep(None)
    assert result["close"]["closed"] == 1 and not team_account_sweep.failed(result), \
        "it stops failing once the account closes"


async def test_a_step_that_fails_does_not_stop_the_others(clients, monkeypatch):
    async def broken(client, *, limit):
        raise RuntimeError("provider down")

    monkeypatch.setattr(team_account_sweep, "close_gone", broken)
    result = await team_account_sweep.sweep(None)
    assert result["close"] == {"error": "RuntimeError"}
    assert result["cleanup"] == {"deleted": 0} and result["failing_closes"] == 0
    assert not team_account_sweep.failed(result)


@pytest.mark.parametrize("failing,code", [(0, 0), (2, 1)])
async def test_the_command_exits_non_zero_only_on_failing_closes(monkeypatch, capsys, failing, code):
    async def sweep(client, *, limit):
        return {"close": {"failed": 3}, "failing_closes": failing}

    async def verified():
        return None

    monkeypatch.setattr(team_account_sweep, "sweep", sweep)
    monkeypatch.setattr("treg.infra.db.verify_db", verified)
    assert await worker._team_accounts_sweep(argparse.Namespace(limit=50)) == code
    assert '"failing_closes"' in capsys.readouterr().out


@pytest.mark.parametrize("command", ["sweep", "close"])
def test_close_still_runs_the_sweep(monkeypatch, command):
    ran = []

    async def run(args):
        ran.append(args.fn)
        return 0

    monkeypatch.setattr(worker, "_run_command", run)
    assert worker.main(["team-accounts", command]) == 0
    assert ran == [worker._team_accounts_sweep]


# ---- AgentLine's event list ---------------------------------------------------------------------

async def test_agentline_lists_events_with_the_main_key():
    seen = []

    def handler(request):
        seen.append((str(request.url.params), request.headers["authorization"]))
        if request.url.params["offset"] == "100":
            return httpx.Response(401, json={"detail": "Invalid or revoked API key."})
        return httpx.Response(200, json={"events": [{"event_id": "e1"}, "junk"], "count": 1,
                                         "limit": 100, "offset": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await agentline_accounts.events(client, "MAIN", limit=100, offset=0) == [{"event_id": "e1"}]
        with pytest.raises(agentline_accounts.AccountApiError) as refused:
            await agentline_accounts.events(client, "MAIN", limit=100, offset=100)
    assert refused.value.status == 401 and "MAIN" not in str(refused.value)
    assert seen[0] == ("limit=100&offset=0", "Bearer MAIN")


async def test_the_sweep_catches_up_only_where_events_are_configured(clients, monkeypatch, events_on):
    api = EventsApi([])
    monkeypatch.setitem(team_accounts_app._APIS, "agentline", api)
    monkeypatch.setattr(type(team_accounts_app.get_settings()), "platform_credential",
                        lambda self, name, default=None: "MAIN" if "agentline" in name.lower() else default)
    assert (await team_account_sweep.sweep(None))["catch_up"] == {
        "agentline": {"applied": 0, "failed": 0}}
    assert api.pages == [0]
    monkeypatch.setattr(team_accounts_app.get_settings(), "agentline_events_secret", "")
    assert (await team_account_sweep.sweep(None))["catch_up"] == {}, "no webhook secret, no catch-up"
    assert api.pages == [0]
