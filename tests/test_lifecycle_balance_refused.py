"""`treg-worker lifecycle balance-refused`: the owner of a paying team that is refused for balance while
its saved card sits idle hears it at most once every two days, and only after ops turns it on."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from conftest import verified_identity, verified_signup
from test_lifecycle_email import _now, _signup, _user, c, resend  # noqa: F401

from treg import worker
from treg.application import lifecycle_email as lc
from treg.config import get_settings
from treg.domain import money
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import CallRecord, CreditBlock, Hold, LifecycleEmail, Membership, Org, User


@pytest.fixture
def on(resend, monkeypatch):
    monkeypatch.setattr(get_settings(), "lifecycle_balance_refused_enabled", True, raising=False)
    return resend


async def _refuse(org_id: int, *, ago: timedelta = timedelta(hours=2), call_ref: str = "abc",
                  said: str = "insufficient_balance", **more) -> None:
    async with session_maker() as db:
        db.add(CallRecord(org_id=org_id, user_email="agent@x.dev", tool_name="x", method="POST", path="/call/x",
                          status_code=402, refused_by="balance", call_ref=call_ref, created_at=_now() - ago,
                          error_response=f"treg: {{'error': '{said}'}}" if said else None, **more))
        await db.commit()


async def _set(org_id: int, **values) -> None:
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(**values))
        await db.commit()


async def _idle_card_team(c, address: str, *, balance_micro: int = 0, refused: bool = True) -> int:
    org_id = await _signup(c, address)
    async with session_maker() as db:
        await money.topup(db, org_id, 10_000_000, f"pi_{org_id}")
        await db.commit()
    await _set(org_id, balance_micro=balance_micro, stripe_default_pm="pm_1", stripe_customer_id="cus_1")
    if refused:
        await _refuse(org_id)
    return org_id


async def _rows() -> list[LifecycleEmail]:
    async with session_maker() as db:
        return list((await db.execute(select(LifecycleEmail).order_by(LifecycleEmail.id))).scalars().all())


async def test_nothing_is_sent_until_it_is_turned_on_and_a_dry_run_still_counts(c, resend):
    await _idle_card_team(c, "owner@acme.dev")
    assert type(get_settings()).model_fields["lifecycle_balance_refused_enabled"].default is False
    assert await lc.run_refused() == {"sent": 0, "failed": 0, "skipped": 0}
    assert await lc.run_refused(dry_run=True) == {"dry_run": True, "refused": 1, "would_email": 1}
    assert resend["sent"] == [] and await _rows() == []


async def test_the_owner_reads_why_and_where_to_change_it(c, on):
    await _idle_card_team(c, "owner@acme.dev", balance_micro=30_000)
    assert (await lc.run_refused())["sent"] == 1
    (sent,) = on["sent"]
    assert sent["to"] == ["owner@acme.dev"]
    assert sent["subject"] == "Calls on owner@acme.dev are being refused: the balance is too low"
    for part in (sent["text"], sent["html"]):
        assert "/app#billing" in part and "turn on auto top-up" in part
    user = await _user(owner="owner@acme.dev")
    assert sent["headers"]["List-Unsubscribe"] == f"<{lc.unsubscribe_url(user.id)}>"
    async with session_maker() as db:
        org = (await db.execute(select(Org))).scalar_one()
    assert (org.autotopup_enabled, org.autotopup_consented_at, org.balance_micro) == (False, None, 30_000)


async def test_a_team_hears_at_most_once_in_two_days(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    assert (await lc.run_refused())["sent"] == 1
    await _refuse(org_id, ago=timedelta(hours=-45, minutes=-30))
    assert (await lc.run_refused(now=_now() + timedelta(hours=47)))["sent"] == 0
    assert await lc.run_refused(now=_now() + timedelta(hours=47), dry_run=True) == {
        "dry_run": True, "refused": 1, "would_email": 0}
    assert (await lc.run_refused(now=_now() + timedelta(hours=48, minutes=1)))["sent"] == 1
    assert [r.step for r in await _rows()] == [1, 2]
    keys = [s["http"]["idempotency-key"] for s in on["sent"]]
    assert len(set(keys)) == 2


async def _told_before(org_id: int, *days_ago: float) -> None:
    user_id = (await _user(owner="a@x.dev")).id
    async with session_maker() as db:
        for step, days in enumerate(days_ago, start=1):
            db.add(LifecycleEmail(user_id=user_id, org_id=org_id, flow=lc.REFUSED_FLOW, step=step, message_id="em",
                                  created_at=_now() - timedelta(days=days)))
        await db.commit()


async def test_five_emails_without_a_change_are_the_last(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    async with session_maker() as db:
        await db.execute(update(CreditBlock).where(CreditBlock.org_id == org_id)
                         .values(created_at=_now() - timedelta(days=30)))
        await db.commit()
    await _told_before(org_id, 11, 9, 7, 5)
    assert (await lc.run_refused())["sent"] == 1   # the fifth
    async with session_maker() as db:
        await db.execute(update(LifecycleEmail).where(LifecycleEmail.step == 5)
                         .values(created_at=_now() - timedelta(days=3)))
        await db.commit()
    owner = lc.Owner(org_id, "t", (await _user(owner="a@x.dev")).id, "a@x.dev")
    assert (await lc.run_refused(dry_run=True))["would_email"] == 0
    assert await lc._claim_refused(owner, _now()) is None
    assert (await lc.run_refused())["sent"] == 0 and len(on["sent"]) == 1


@pytest.mark.parametrize("change", ["top_up", "auto_top_up_on_then_off"])
async def test_a_change_by_the_team_starts_the_count_again(c, on, change):
    org_id = await _idle_card_team(c, "a@x.dev")
    changed_at = _now() - timedelta(days=4)
    topped_up_at = changed_at if change == "top_up" else _now() - timedelta(days=30)
    async with session_maker() as db:
        await db.execute(update(CreditBlock).where(CreditBlock.org_id == org_id).values(created_at=topped_up_at))
        await db.commit()
    if change != "top_up":
        await _set(org_id, autotopup_consented_at=changed_at)
    await _told_before(org_id, 13, 11, 9, 7, 5, 3)
    assert (await lc.run_refused())["sent"] == 1


async def test_the_banner_limit_reaches_the_billing_page_only_when_turned_on(c, monkeypatch):
    r = await verified_signup(c, json={"email": "a@x.dev"})
    headers = {"X-Treg-Token": r.json()["token"]}
    assert type(get_settings()).model_fields["balance_refused_banner_enabled"].default is False
    assert (await c.get("/billing", headers=headers)).json()["refused_banner_below_micro"] == 0
    monkeypatch.setattr(get_settings(), "balance_refused_banner_enabled", True, raising=False)
    assert (await c.get("/billing", headers=headers)).json()["refused_banner_below_micro"] == lc.EMPTY_BELOW_MICRO


async def test_a_run_that_scanned_before_another_run_sent_does_not_send_again(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    owner = lc.Owner(org_id, "t", (await _user(owner="a@x.dev")).id, "a@x.dev")
    assert await lc._claim_refused(owner, _now()) is not None
    assert await lc._claim_refused(owner, _now()) is None


async def test_each_team_of_one_owner_is_told(c, on):
    first = await _idle_card_team(c, "two@x.dev")
    token = await verified_identity(c, "two@x.dev")
    r = await c.post("/orgs", json={"name": "second"}, headers={"X-Treg-Token": token})
    assert r.status_code == 200, r.text
    second = r.json()["org_id"]
    async with session_maker() as db:
        await money.topup(db, second, 10_000_000, "pi_second")
        await db.commit()
    await _set(second, balance_micro=0, stripe_default_pm="pm_2")
    await _refuse(second)
    assert (await lc.run_refused())["sent"] == 2
    assert {r.org_id for r in await _rows()} == {first, second}


@pytest.mark.parametrize("values", [
    {"autotopup_enabled": True}, {"stripe_default_pm": None}, {"balance_micro": 50_000}, {"suspended": True},
    {"autotopup_disabled_reason": "card_declined"}, {"autotopup_disabled_reason": "authentication_required"},
    {"autotopup_disabled_reason": "payment_refunded"},
])
async def test_a_team_in_any_other_state_is_left_alone(c, on, values):
    org_id = await _idle_card_team(c, "a@x.dev")
    owner = lc.Owner(org_id, "t", (await _user(owner="a@x.dev")).id, "a@x.dev")
    await _set(org_id, **values)
    assert (await lc.run_refused(dry_run=True))["refused"] == 0
    assert await lc._claim_refused(owner, _now()) is None   # changed between the scan and the send
    assert (await lc.run_refused())["sent"] == 0 and on["sent"] == []


async def test_no_email_without_a_refused_call_of_the_caller(c, on):
    org_id = await _idle_card_team(c, "a@x.dev", refused=False)
    await _refuse(org_id, call_ref="abc:fallback")
    await _refuse(org_id, ago=timedelta(hours=5))
    assert (await lc.run_refused())["sent"] == 0
    await _refuse(org_id)
    assert (await lc.run_refused())["sent"] == 1


async def test_credit_in_the_allowance_hold_counts_as_balance(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    async with session_maker() as db:
        db.add(Hold(id=f"allowance:{org_id}", org_id=org_id, amount_micro=800_000, allowance=True))
        await db.commit()
    assert (await lc.run_refused())["sent"] == 0
    async with session_maker() as db:
        await db.execute(update(Hold).where(Hold.org_id == org_id).values(amount_micro=40_000))
        await db.commit()
    assert (await lc.run_refused())["sent"] == 1


async def test_an_owner_who_opted_out_and_a_team_that_never_paid_are_left_alone(c, on):
    await _idle_card_team(c, "out@x.dev")
    never_paid = await _signup(c, "free@x.dev")
    await _set(never_paid, balance_micro=0, stripe_default_pm="pm_1")
    await _refuse(never_paid)
    async with session_maker() as db:
        await db.execute(update(User).where(User.email == "out@x.dev").values(lifecycle_email_off_at=_now()))
        await db.commit()
    assert (await lc.run_refused())["sent"] == 0 and on["sent"] == []


async def test_a_refused_send_is_tried_again_and_a_run_stops_at_its_limit(c, on):
    for i in range(3):
        await _idle_card_team(c, f"p{i}@x.dev")
    on["fail"] = True
    assert await lc.run_refused(limit=2) == {"sent": 0, "failed": 2, "skipped": 0} and await _rows() == []
    on["fail"] = False
    assert (await lc.run_refused(limit=2))["sent"] == 2
    assert (await lc.run_refused(limit=2))["sent"] == 1


async def test_the_worker_command_prints_its_counts(c, on, monkeypatch, capsys):
    async def schema_ok():
        return None

    monkeypatch.setattr(infra_db, "verify_db", schema_ok)
    await _idle_card_team(c, "a@x.dev")
    for dry, said in ((True, {"dry_run": True, "refused": 1, "would_email": 1}),
                      (False, {"sent": 1, "failed": 0, "skipped": 0})):
        args = argparse.Namespace(limit=200, lookback_hours=3, dry_run=dry)
        assert await worker._lifecycle_balance_refused(args) == 0
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == said


async def test_a_retry_with_the_same_key_sends_the_same_body_when_the_balance_moved(c, on, monkeypatch):
    org_id = await _idle_card_team(c, "a@x.dev", balance_micro=30_000)
    record = lc._record

    async def lost(claim, message_id):   # Resend took the email, its answer never came back
        return await record(claim, None)

    monkeypatch.setattr(lc, "_record", lost)
    assert (await lc.run_refused())["failed"] == 1
    monkeypatch.setattr(lc, "_record", record)
    await _set(org_id, balance_micro=10_000)
    assert (await lc.run_refused())["sent"] == 1
    first, second = on["sent"]
    assert first["http"]["idempotency-key"] == second["http"]["idempotency-key"]
    assert {k: v for k, v in first.items() if k != "http"} == {k: v for k, v in second.items() if k != "http"}


async def test_the_stop_counts_the_teams_emails_whoever_got_them(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    async with session_maker() as db:
        await db.execute(update(CreditBlock).where(CreditBlock.org_id == org_id)
                         .values(created_at=_now() - timedelta(days=30)))
        await db.commit()
    await _told_before(org_id, 11, 9, 7, 5, 3)
    async with session_maker() as db:   # two of the five went to an earlier owner
        await db.execute(update(LifecycleEmail).where(LifecycleEmail.step <= 2).values(user_id=999_999))
        await db.commit()
    assert (await lc.run_refused(dry_run=True))["would_email"] == 0


async def test_another_teams_emails_do_not_use_up_this_teams(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    await _told_before(org_id + 1_000, 11, 9, 7, 5, 3)
    assert (await lc.run_refused())["sent"] == 1
    assert [r.step for r in await _rows()][-1] == 6


async def test_a_first_owner_who_opted_out_is_not_replaced_by_the_next(c, on):
    org_id = await _idle_card_team(c, "a@x.dev")
    await _signup(c, "second@x.dev")
    async with session_maker() as db:
        second = (await db.execute(select(User).where(User.email == "second@x.dev"))).scalar_one()
        db.add(Membership(org_id=org_id, user_id=second.id, role="owner", token_hash="h2"))
        await db.execute(update(User).where(User.email == "a@x.dev").values(lifecycle_email_off_at=_now()))
        await db.commit()
    assert (await lc.run_refused())["sent"] == 0 and on["sent"] == []


@pytest.mark.parametrize(("attempt", "sent"), [("insufficient_balance", 1), ("route_max_cost", 0), (None, 0)])
async def test_a_routed_call_counts_only_when_an_attempt_was_refused_for_balance(c, on, attempt, sent):
    org_id = await _idle_card_team(c, "a@x.dev", refused=False)
    await _refuse(org_id, call_ref="abc", said="", credential_tier="routed")
    if attempt:
        await _refuse(org_id, call_ref="abc:r1", said=attempt)
    assert (await lc.run_refused())["sent"] == sent


async def test_a_callers_own_cost_ceiling_is_not_a_low_balance(c, on):
    org_id = await _idle_card_team(c, "a@x.dev", refused=False)
    await _refuse(org_id, said="route_max_cost")
    assert (await lc.run_refused())["sent"] == 0
