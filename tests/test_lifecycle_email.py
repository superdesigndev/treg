"""`treg-worker lifecycle free-credit-used-up`: the owner of a team that never bought credit and is
turned down for balance after spending its free credit hears it once, and once more three days
later, and never again after paying, being suspended or unsubscribing."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from conftest import verified_identity, verified_signup

from treg import email, worker
from treg.api import app
from treg.application import lifecycle_email as lc
from treg.config import get_settings
from treg.domain import money
from treg.infra import db as infra_db
from treg.infra.db import reset_db, session_maker
from treg.models import ApiKeySpendDay, CallRecord, Hold, LifecycleEmail, Membership, Org, User

DAY = timedelta(days=1)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
async def c():
    await reset_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client


@pytest.fixture
def resend(monkeypatch):
    """Resend, recording each request's HTTP headers (`http`) and JSON body; `fail` makes it refuse."""
    s = get_settings()
    monkeypatch.setattr(s, "lifecycle_email_from", "treg <dev@updates.example.dev>", raising=False)
    monkeypatch.setattr(s, "lifecycle_email_reply_to", "dev@example.dev", raising=False)
    monkeypatch.setattr(s, "updates_resend_api_key", "re_lifecycle", raising=False)
    box = {"sent": [], "fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if box["fail"]:
            return httpx.Response(500, json={"message": "down"})
        box["sent"].append({"http": dict(request.headers), **json.loads(request.content)})
        return httpx.Response(200, json={"id": f"em_{len(box['sent'])}"})

    real = httpx.AsyncClient
    monkeypatch.setattr(email.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    return box


async def _signup(c, address: str) -> int:
    r = await verified_signup(c, json={"email": address})
    assert r.status_code == 200, r.text
    return r.json()["org_id"]


async def _spend_and_refuse(org_id: int, address: str, *, refused_ago: timedelta = timedelta(hours=2)) -> None:
    async with session_maker() as db:
        await money.reserve(db, org_id, "drain", 1_000_000)
    async with session_maker() as db:
        db.add(CallRecord(org_id=org_id, user_email=address, tool_name="x", method="POST", path="/call/x",
                          status_code=402, refused_by="balance", created_at=_now() - refused_ago))
        await db.commit()


async def _out_of_free_credit(c, address: str, **kw) -> int:
    """A signed-up team that spent its free credit and was refused for balance."""
    org_id = await _signup(c, address)
    await _spend_and_refuse(org_id, address, **kw)
    return org_id


async def test_off_until_the_sender_is_set(c, resend, monkeypatch):
    await _out_of_free_credit(c, "a@x.dev")
    monkeypatch.setattr(get_settings(), "lifecycle_email_from", "", raising=False)
    assert type(get_settings()).model_fields["lifecycle_email_from"].default == ""
    assert (await lc.run())["step1"]["sent"] == 0 and resend["sent"] == []


async def test_the_owner_hears_once_what_the_free_credit_bought(c, resend):
    org_id = await _out_of_free_credit(c, "owner@acme.dev")
    async with session_maker() as db:
        db.add(ApiKeySpendDay(org_id=org_id, day="2026-11-01", api_key_id=0, endpoint_id="a.search",
                              spent_micro=600_000, charges=300))
        db.add(ApiKeySpendDay(org_id=org_id, day="2026-11-02", api_key_id=0, endpoint_id="b.find",
                              spent_micro=400_000, charges=100))
        for _ in range(11):
            db.add(CallRecord(org_id=org_id, user_email="owner@acme.dev", tool_name="x", method="POST",
                              path="/call/x", status_code=402, refused_by="balance",
                              created_at=_now() - timedelta(hours=3)))
        await db.commit()
    assert (await lc.run())["step1"]["sent"] == 1
    (sent,) = resend["sent"]
    assert sent["to"] == ["owner@acme.dev"] and sent["from"] == "treg <dev@updates.example.dev>"
    assert sent["reply_to"] == "dev@example.dev" and sent["http"]["authorization"] == "Bearer re_lifecycle"
    assert sent["subject"] == "Your free credit on owner@acme.dev is used up"
    text = sent["text"]
    assert "used all the free credit" in text and "turned down 12 calls from your agents" in text
    assert "Free credit used: $1.00\nWhat it covered: 400 calls over 2 days\n" in text
    assert "a.search" not in text + sent["html"] and "b.find" not in text + sent["html"]
    assert "$10 of credit covers about 4,000 more calls, about 2 weeks of use" in text
    assert "\u2014" not in text + sent["html"]
    user_id = (await _user(owner="owner@acme.dev")).id
    assert sent["http"]["idempotency-key"] == f"lifecycle/free_credit_used_up/1/{user_id}"
    unsubscribe = sent["headers"]["List-Unsubscribe"].strip("<>")
    assert sent["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert unsubscribe in sent["text"] and parse_qs(urlsplit(unsubscribe).query)["u"] == [str(user_id)]
    assert (await lc.run())["step1"]["sent"] == 0 and len(resend["sent"]) == 1
    async with session_maker() as db:
        (row,) = (await db.execute(select(LifecycleEmail))).scalars().all()
    assert (row.org_id, row.step, row.message_id) == (org_id, 1, "em_1")


async def test_a_team_a_promo_link_funded_hears_when_its_credit_is_used_up(c, resend):
    from treg.domain.identity import promotions
    async with session_maker() as db:
        await promotions.create_campaign(db, code="creator", amount_micro=1_000_000, cap=5)
        await db.commit()
    r = await verified_signup(c, json={"email": "viewer@acme.dev"}, headers={"Cookie": "treg_promo=creator"})
    assert r.status_code == 200, r.text
    org_id = r.json()["org_id"]
    await _spend_and_refuse(org_id, "viewer@acme.dev")
    assert (await lc.run())["step1"]["sent"] == 1


async def _user(*, owner: str) -> User:
    async with session_maker() as db:
        return (await db.execute(select(User).where(User.email == owner))).scalar_one()


@pytest.mark.parametrize(("calls", "days", "per_topup", "said"), [
    (400, 2, 4_000, "about 2 weeks"), (100, 1, 600, "about 6 days"), (100, 1, 50, "about 1 day"),
    (2_200, 35, 22_000, "about 11 months"),
])
def test_how_long_a_top_up_lasts_is_said_at_the_teams_pace(calls, days, per_topup, said):
    use = email.FreeCreditUse(free_micro=1_000_000, calls=calls, active_days=days, refused=0, topup_usd=10,
                              calls_per_topup=per_topup)
    assert email._lasts(use) == said


@pytest.mark.parametrize("refused_ago", [timedelta(minutes=30), timedelta(hours=4)])
async def test_a_refusal_too_new_or_past_the_lookback_waits_or_is_left(c, resend, refused_ago):
    await _out_of_free_credit(c, "a@x.dev", refused_ago=refused_ago)
    assert (await lc.run())["step1"]["sent"] == 0 and resend["sent"] == []


async def test_a_longer_lookback_catches_up_older_refusals(c, resend):
    await _out_of_free_credit(c, "a@x.dev", refused_ago=timedelta(days=10))
    assert (await lc.run())["step1"]["sent"] == 0
    assert (await lc.run(lookback_s=14 * 86400))["step1"]["sent"] == 1


async def test_only_a_team_that_never_paid_suspended_or_left_credit_is_emailed(c, resend):
    paid = await _out_of_free_credit(c, "paid@x.dev")
    async with session_maker() as db:
        await money.topup(db, paid, 10_000_000, "pi_paid")
        await db.execute(update(Org).where(Org.id == paid).values(balance_micro=0))
        await db.commit()
    suspended = await _out_of_free_credit(c, "suspended@x.dev")
    left = await _out_of_free_credit(c, "left@x.dev")
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == suspended).values(suspended=True))
        await db.execute(update(Org).where(Org.id == left).values(balance_micro=50_000))
        await db.commit()
    await _out_of_free_credit(c, "due@x.dev")
    assert (await lc.run())["step1"]["sent"] == 1
    assert [s["to"] for s in resend["sent"]] == [["due@x.dev"]]


async def test_a_team_whose_credit_is_in_its_allowance_hold_is_not_told_it_is_used_up(c, resend):
    """An active team's credit moves from the balance column into its allowance hold. Refused
    once for a call priced above what is left, it still has credit: no email, at the scan or at
    the send-time check, until the hold is spent too."""
    org_id = await _signup(c, "active@x.dev")
    async with session_maker() as db:
        db.add(Hold(id=f"allowance:{org_id}", org_id=org_id, amount_micro=800_000, allowance=True))
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=0))
        db.add(CallRecord(org_id=org_id, user_email="active@x.dev", tool_name="x", method="POST",
                          path="/call/x", status_code=402, refused_by="balance",
                          created_at=_now() - timedelta(hours=2)))
        await db.commit()
        owner = lc.Owner(org_id, "t", (await db.execute(
            select(Membership.user_id).where(Membership.org_id == org_id))).scalar_one(), "active@x.dev")
        assert not await lc._still_eligible(db, owner)
    assert (await lc.run())["step1"]["sent"] == 0 and resend["sent"] == []
    async with session_maker() as db:
        await db.execute(update(Hold).where(Hold.org_id == org_id).values(amount_micro=40_000))
        await db.commit()
    assert (await lc.run())["step1"]["sent"] == 1


async def test_one_person_hears_once_whichever_team_brought_them_in(c, resend):
    first = await _out_of_free_credit(c, "two@x.dev")
    token = await verified_identity(c, "two@x.dev")
    second = (await c.post("/orgs", json={"name": "second"}, headers={"X-Treg-Token": token})).json()["org_id"]
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == second).values(balance_micro=0))
        db.add(CallRecord(org_id=second, user_email="two@x.dev", tool_name="x", method="POST", path="/call/x",
                          status_code=402, refused_by="balance", created_at=_now() - timedelta(hours=2)))
        await db.commit()
    assert (await lc.run())["step1"]["sent"] == 1
    async with session_maker() as db:
        (row,) = (await db.execute(select(LifecycleEmail))).scalars().all()
    assert row.org_id == first


async def test_a_reminder_three_days_later_and_nothing_after(c, resend):
    await _out_of_free_credit(c, "a@x.dev")
    assert (await lc.run())["step1"]["sent"] == 1
    assert (await lc.run(now=_now() + 2 * DAY))["step2"]["sent"] == 0
    out = await lc.run(now=_now() + 3 * DAY + timedelta(minutes=1))
    assert out["step2"]["sent"] == 1 and out["step1"]["sent"] == 0
    assert "last email we send about it" in resend["sent"][1]["text"]
    assert resend["sent"][1]["http"]["idempotency-key"].startswith("lifecycle/free_credit_used_up/2/")
    assert (await lc.run(now=_now() + 9 * DAY))["step2"]["sent"] == 0 and len(resend["sent"]) == 2


async def test_a_reminder_more_than_two_days_late_is_dropped(c, resend):
    await _out_of_free_credit(c, "a@x.dev")
    await lc.run()
    assert (await lc.run(now=_now() + 5 * DAY + timedelta(minutes=1)))["step2"]["sent"] == 0
    assert len(resend["sent"]) == 1


async def test_no_reminder_once_the_team_paid(c, resend):
    org_id = await _out_of_free_credit(c, "a@x.dev")
    await lc.run()
    async with session_maker() as db:
        await money.topup(db, org_id, 10_000_000, "pi_a")
        await db.commit()
    out = await lc.run(now=_now() + 4 * DAY)
    assert out["step2"] == {"sent": 0, "failed": 0, "skipped": 1} and len(resend["sent"]) == 1


async def test_a_refused_send_is_released_for_the_next_run(c, resend):
    await _out_of_free_credit(c, "a@x.dev")
    resend["fail"] = True
    assert (await lc.run())["step1"]["failed"] == 1
    async with session_maker() as db:
        assert (await db.execute(select(LifecycleEmail))).scalars().all() == []
    resend["fail"] = False
    assert (await lc.run())["step1"]["sent"] == 1


async def test_every_page_and_chunk_of_teams_is_read(c, resend, monkeypatch):
    monkeypatch.setattr(lc, "CHUNK", 2)
    for i in range(5):
        await _out_of_free_credit(c, f"p{i}@x.dev")
    assert (await lc.run(page=2))["step1"]["sent"] == 5


async def test_an_unreadable_usage_leaves_no_claim_and_the_next_run_sends(c, resend, monkeypatch):
    from sqlalchemy.exc import OperationalError

    await _out_of_free_credit(c, "a@x.dev")
    await _out_of_free_credit(c, "b@x.dev")
    usage = lc._usage
    broken = {"a@x.dev"}

    async def flaky(org_id, **kw):
        async with session_maker() as db:
            owner = (await db.execute(select(User.email).join(Membership, Membership.user_id == User.id)
                                      .where(Membership.org_id == org_id))).scalar()
        if owner in broken:
            raise OperationalError("SELECT", {}, Exception("canceling statement due to statement timeout"))
        return await usage(org_id, **kw)

    monkeypatch.setattr(lc, "_usage", flaky)
    assert (await lc.run())["step1"] == {"sent": 1, "failed": 1, "skipped": 0}
    async with session_maker() as db:
        assert len((await db.execute(select(LifecycleEmail))).scalars().all()) == 1
    broken.clear()
    assert (await lc.run())["step1"]["sent"] == 1
    assert sorted(s["to"][0] for s in resend["sent"]) == ["a@x.dev", "b@x.dev"]


async def test_a_run_sends_at_most_its_limit(c, resend):
    for i in range(3):
        await _out_of_free_credit(c, f"p{i}@x.dev")
    assert (await lc.run(limit=2))["step1"]["sent"] == 2
    assert (await lc.run(limit=2))["step1"]["sent"] == 1


async def test_unsubscribe_needs_the_signed_link_and_a_post(c, resend):
    await _out_of_free_credit(c, "a@x.dev")
    user = await _user(owner="a@x.dev")
    url = lc.unsubscribe_url(user.id)
    path = url[url.index("/email/unsubscribe"):]
    page = await c.get(path)
    assert page.status_code == 200 and 'method="post"' in page.text
    assert (await _user(owner="a@x.dev")).lifecycle_email_off_at is None
    forged = await c.post(f"/email/unsubscribe?u={user.id}&t=forged")
    assert forged.status_code == 400 and (await _user(owner="a@x.dev")).lifecycle_email_off_at is None
    other = lc.unsubscribe_token(user.id + 1)
    assert (await c.post(f"/email/unsubscribe?u={user.id}&t={other}")).status_code == 400
    one_click = await c.post(path, content="List-Unsubscribe=One-Click",
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert one_click.status_code == 200 and (await _user(owner="a@x.dev")).lifecycle_email_off_at is not None
    assert (await lc.run())["step1"]["sent"] == 0 and resend["sent"] == []


async def test_an_unsubscribe_link_is_never_a_sign_in(c):
    await _signup(c, "a@x.dev")
    user = await _user(owner="a@x.dev")
    token = lc.unsubscribe_token(user.id)
    assert (await c.get("/orgs", headers={"X-Treg-Token": token})).status_code == 401
    c.cookies.set("treg_session", token)
    assert (await c.get("/orgs")).status_code == 401


async def test_the_worker_command_prints_its_counts(c, resend, monkeypatch, capsys):
    async def schema_ok():
        return None

    monkeypatch.setattr(infra_db, "verify_db", schema_ok)
    await _out_of_free_credit(c, "a@x.dev")
    assert await worker._lifecycle_free_credit_used_up(argparse.Namespace(limit=200, lookback_hours=3)) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["step1"]["sent"] == 1
