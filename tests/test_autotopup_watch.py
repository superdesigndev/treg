"""`treg-worker billing autotopup-blocked`: an operator hears which paying team its own auto top-up
settings are refusing, and which setting it is, without the check moving any money."""

from __future__ import annotations

import argparse
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from asyncpg.exceptions import InterfaceError, QueryCanceledError, SerializationError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.exc import DBAPIError

from conftest import verified_signup

from treg import worker
from treg.api import app
from treg.application import autotopup_watch as watch
from treg.application import billing
from treg.config import get_settings
from treg.domain import money
from treg.infra import db as infra_db
from treg.infra import slack
from treg.infra.db import reset_db, session_maker
from treg.models import CallRecord, LedgerEntry, Org


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
async def c(monkeypatch):
    await reset_db()
    monkeypatch.setattr(get_settings(), "ops_slack_webhook_url", "", raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client


async def _team(c, email: str, *, refused: int, refused_before: int = 0, auto_topups: int = 1,
                bought: bool = True, **org) -> int:
    r = await verified_signup(c, json={"email": email})
    assert r.status_code == 200, r.text
    org_id = r.json()["org_id"]
    now = _now()
    async with session_maker() as db:
        if bought:
            for i in range(auto_topups):
                await money.topup(db, org_id, 50_000_000, f"pi_{org_id}_{i}", meta={"auto": True})
        for i in range(4):
            db.add(LedgerEntry(id=uuid.uuid4().hex, org_id=org_id, kind="settle", amount_micro=-2_500_000,
                               created_at=now - timedelta(minutes=10 + i)))
        for n, ago in ((refused, timedelta(minutes=5)), (refused_before, timedelta(minutes=70))):
            for _ in range(n):
                db.add(CallRecord(org_id=org_id, user_email=email, tool_name="x", method="POST", path="/call/x",
                                  status_code=402, refused_by="balance", created_at=now - ago))
        db.add(CallRecord(org_id=org_id, user_email=email, tool_name="x", method="POST", path="/call/x",
                          status_code=200, created_at=now - timedelta(minutes=5)))
        fields = {"balance_micro": 100_000, "autotopup_enabled": True, "autotopup_consented_at": now,
                  "stripe_customer_id": f"cus_{org_id}", "stripe_default_pm": "pm_card", **org}
        await db.execute(update(Org).where(Org.id == org_id).values(**fields))
        await db.commit()
    return org_id


async def _schema_ok() -> None:
    """The worker's startup schema check, which a test database does not need to pass."""


async def test_each_blocking_limit_is_named_with_the_teams_own_numbers(c):
    now = _now()
    capped = await _team(c, "capped@x.dev", refused=30, auto_topups=2, autotopup_amount_micro=50_000_000,
                         autotopup_monthly_cap_micro=100_000_000)
    hourly = await _team(c, "hourly@x.dev", refused=40, refused_before=25, autotopup_amount_micro=50_000_000,
                         autotopup_max_per_hour=1, autotopup_last_attempt_at=now - timedelta(minutes=20))
    failing = await _team(c, "failing@x.dev", refused=25, autotopup_failures=3)
    off = await _team(c, "off@x.dev", refused=21, autotopup_enabled=False, autotopup_disabled_reason="no_card",
                      stripe_default_pm=None)
    await _team(c, "quiet@x.dev", refused=19)
    await _team(c, "rich@x.dev", refused=50, balance_micro=900_000_000)
    await _team(c, "never-paid@x.dev", refused=50, bought=False)

    found = {b.org_id: b for b in await watch.find_blocked(now=now, min_refusals=20)}

    assert set(found) == {capped, hourly, failing, off}
    assert found[capped].limit == watch.LIMIT_MONTHLY_CAP
    assert "$100.00 of $100.00" in found[capped].detail
    assert found[hourly].limit == watch.LIMIT_PER_HOUR
    assert "at most 1 charge(s) per hour of $50.00" in found[hourly].detail
    assert (found[hourly].refused_last_hour, found[hourly].refused_hour_before) == (40, 25)
    assert not found[hourly].new and found[capped].new
    assert found[failing].limit == watch.LIMIT_FAILURES
    assert found[off].limit == watch.LIMIT_OFF and "no_card" in found[off].detail
    b = found[hourly]
    assert (b.spent_last_hour_micro, b.settled_last_hour) == (10_000_000, 4)
    assert b.turned_away_micro() == 40 * 2_500_000
    assert b.owner_email == "hourly@x.dev"


async def test_the_check_moves_no_money(c):
    org_id = await _team(c, "capped@x.dev", refused=30, autotopup_monthly_cap_micro=20_000_000)
    async with session_maker() as db:
        before = (await db.get(Org, org_id)).balance_micro
    await watch.find_blocked(min_refusals=1)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        assert org.balance_micro == before and org.autotopup_last_attempt_at is None


def _wrapped(error: Exception) -> DBAPIError:
    return DBAPIError("SELECT 1", {}, error)


CONFLICT = _wrapped(SerializationError("canceling statement due to conflict with recovery"))


def _interrupted(monkeypatch, *, session: int, error: Exception, times: int):
    """Fail the query of the `session`-th read session, and of the `times` - 1 after it, with `error`.
    Returns the waits as (seconds, sessions open meanwhile)."""
    opened = open_now = 0
    waits: list[tuple[float, int]] = []

    @asynccontextmanager
    async def read_session():
        nonlocal opened, open_now
        opened += 1
        async with session_maker() as db:
            open_now += 1
            try:
                if session <= opened < session + times:
                    run = db.execute

                    async def execute(statement, *args, **kwargs):
                        if "statement_timeout" in str(statement):
                            return await run(statement, *args, **kwargs)
                        raise error
                    db.execute = execute
                yield db
            finally:
                open_now -= 1

    async def sleep(seconds):
        waits.append((seconds, open_now))

    monkeypatch.setattr(watch, "read_session_maker", read_session)
    monkeypatch.setattr(watch.asyncio, "sleep", sleep)
    return waits


# Session 1 reads the candidates, session 2 the first team.
@pytest.mark.parametrize("session", [1, 2])
@pytest.mark.parametrize("error", [CONFLICT, InterfaceError("connection is closed")])
async def test_a_read_the_replica_interrupts_is_tried_again_with_no_session_open(c, monkeypatch, session, error):
    teams = {await _team(c, f"t{i}@x.dev", refused=30, autotopup_failures=3) for i in range(2)}
    waits = _interrupted(monkeypatch, session=session, error=error, times=3)
    assert sorted(b.org_id for b in await watch.find_blocked(min_refusals=20)) == sorted(teams)
    assert waits == [(s, 0) for s in watch._CONFLICT_WAITS_S]


async def test_a_replica_conflict_that_lasts_fails_the_run(c, monkeypatch):
    await _team(c, "t@x.dev", refused=30, autotopup_failures=3)
    waits = _interrupted(monkeypatch, session=2, error=CONFLICT, times=4)
    with pytest.raises(DBAPIError, match="conflict with recovery"):
        await watch.find_blocked(min_refusals=20)
    assert len(waits) == len(watch._CONFLICT_WAITS_S)


async def test_a_statement_timeout_is_not_tried_again(c, monkeypatch):
    await _team(c, "t@x.dev", refused=30, autotopup_failures=3)
    timeout = _wrapped(QueryCanceledError("canceling statement due to statement timeout"))
    waits = _interrupted(monkeypatch, session=2, error=timeout, times=1)
    with pytest.raises(DBAPIError, match="statement timeout"):
        await watch.find_blocked(min_refusals=20)
    assert waits == []


async def test_the_worker_posts_new_teams_every_run_and_standing_ones_once_a_day(c, monkeypatch, capsys):
    now = _now()
    new = await _team(c, "new@x.dev", refused=30, autotopup_failures=3)
    standing = await _team(c, "standing@x.dev", refused=30, refused_before=30, autotopup_failures=3)
    monkeypatch.setattr(get_settings(), "ops_slack_webhook_url", "https://hooks.slack.test/ops", raising=False)
    monkeypatch.setattr(infra_db, "verify_db", _schema_ok)
    posted: list[str] = []

    async def post(url, text, **kw):
        posted.append(text)

    monkeypatch.setattr(slack, "post", post)
    other_hour = (now.hour + 12) % 24
    assert await worker._billing_autotopup_blocked(argparse.Namespace(min_refusals=20, digest_hour=other_hour)) == 0
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert {r["org_id"] for r in report} == {new, standing}
    [text] = posted
    assert f"team {new}, owner new@x.dev" in text and f"team {standing}" not in text
    assert "card_failures" in text and "refusals include retries" in text

    posted.clear()
    assert await worker._billing_autotopup_blocked(argparse.Namespace(min_refusals=20, digest_hour=now.hour)) == 0
    [text] = posted
    assert f"team {new}" in text and f"team {standing}" in text


async def test_nothing_is_posted_when_no_team_is_refused(c, monkeypatch, capsys):
    await _team(c, "quiet@x.dev", refused=0)
    monkeypatch.setattr(get_settings(), "ops_slack_webhook_url", "https://hooks.slack.test/ops", raising=False)
    monkeypatch.setattr(infra_db, "verify_db", _schema_ok)
    posted: list[str] = []

    async def post(url, text, **kw):
        posted.append(text)

    monkeypatch.setattr(slack, "post", post)
    hour = _now().hour
    assert await worker._billing_autotopup_blocked(argparse.Namespace(min_refusals=20, digest_hour=hour)) == 0
    assert posted == [] and json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == []


def test_the_limits_follow_the_order_attempt_auto_topup_checks_them():
    now = _now()
    org = Org(id=1, name="t", slug="t", autotopup_enabled=True, autotopup_consented_at=now, stripe_customer_id="cus", stripe_default_pm="pm",
              autotopup_amount_micro=50_000_000, autotopup_monthly_cap_micro=100_000_000, autotopup_max_per_hour=1,
              autotopup_last_attempt_at=now - timedelta(minutes=5))
    assert watch.blocking_limit(org, now=now, month_spend_micro=100_000_000)[0] == watch.LIMIT_PER_HOUR
    org.autotopup_last_attempt_at = now - timedelta(hours=2)
    assert watch.blocking_limit(org, now=now, month_spend_micro=100_000_000)[0] == watch.LIMIT_MONTHLY_CAP
    assert watch.blocking_limit(org, now=now, month_spend_micro=0)[0] == watch.LIMIT_REFILL_DUE
    org.autotopup_failures = 1
    org.autotopup_last_attempt_at = now - timedelta(minutes=30)
    assert watch.blocking_limit(org, now=now, month_spend_micro=0)[0] == watch.LIMIT_RETRY_WAIT
    assert billing.autotopup_wait_s(org) == get_settings().autotopup_cooldown_s


async def test_dormant_low_balance_teams_do_not_crowd_out_a_refused_one(c):
    for i in range(3):
        await _team(c, f"dormant{i}@x.dev", refused=0)
    refused = await _team(c, "refused@x.dev", refused=50, autotopup_failures=3)
    assert [b.org_id for b in await watch.find_blocked(min_refusals=20, page=2)] == [refused]


async def test_a_team_below_the_floor_the_hour_before_is_still_new(c):
    org_id = await _team(c, "late@x.dev", refused=300, refused_before=5, autotopup_failures=3)
    [b] = await watch.find_blocked(min_refusals=20)
    assert b.org_id == org_id and b.new


async def test_a_card_without_consent_is_named_as_such(c):
    await _team(c, "noconsent@x.dev", refused=30, autotopup_consented_at=None)
    [b] = await watch.find_blocked(min_refusals=20)
    assert b.limit == watch.LIMIT_NO_CONSENT


async def test_a_team_that_never_turned_auto_top_up_on_is_named_as_paying_by_hand(c):
    await _team(c, "manual@x.dev", refused=30, autotopup_enabled=False, autotopup_consented_at=None)
    [b] = await watch.find_blocked(min_refusals=20)
    assert b.limit == watch.LIMIT_OFF and "never turned on" in b.detail


async def test_only_teams_held_against_their_wish_are_posted(c, monkeypatch, capsys):
    declined = await _team(c, "declined@x.dev", refused=30, autotopup_enabled=False,
                           autotopup_disabled_reason="max_attempts:card_declined")
    capped = await _team(c, "capped@x.dev", refused=30, autotopup_failures=3)
    switched_off = await _team(c, "off@x.dev", refused=30, autotopup_enabled=False)
    by_hand = await _team(c, "byhand@x.dev", refused=30, autotopup_enabled=False, autotopup_consented_at=None)
    monkeypatch.setattr(get_settings(), "ops_slack_webhook_url", "https://hooks.slack.test/ops", raising=False)
    monkeypatch.setattr(infra_db, "verify_db", _schema_ok)
    posted: list[str] = []

    async def post(url, text, **kw):
        posted.append(text)

    monkeypatch.setattr(slack, "post", post)
    assert await worker._billing_autotopup_blocked(argparse.Namespace(min_refusals=20, digest_hour=_now().hour)) == 0
    report = {r["org_id"]: r for r in json.loads(capsys.readouterr().out.strip().splitlines()[-1])}
    assert set(report) == {declined, capped, switched_off, by_hand}
    assert report[switched_off]["chosen_by_team"] and report[by_hand]["chosen_by_team"]
    assert not report[declined]["chosen_by_team"] and not report[capped]["chosen_by_team"]
    [text] = posted
    assert f"team {declined}," in text and f"team {capped}," in text
    assert f"team {switched_off}," not in text and f"team {by_hand}," not in text


async def test_choices_move_with_the_teams_own_acts_not_with_an_automatic_top_up(c):
    org_id = await _team(c, "capped@x.dev", refused=30, autotopup_monthly_cap_micro=20_000_000)
    [first] = await watch.find_blocked(min_refusals=20)
    async with session_maker() as db:
        await money.topup(db, org_id, 50_000_000, "pi_auto_more", meta={"auto": True})
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=100_000))
        await db.commit()
    [auto] = await watch.find_blocked(min_refusals=20)
    assert auto.choices == first.choices
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(autotopup_monthly_cap_micro=40_000_000))
        await db.commit()
    [raised] = await watch.find_blocked(min_refusals=20)
    async with session_maker() as db:
        await money.topup(db, org_id, 1_000_000, "pi_by_hand", meta={})
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=100_000))
        await db.commit()
    [by_hand] = await watch.find_blocked(min_refusals=20)
    assert len({first.choices, raised.choices, by_hand.choices}) == 3
