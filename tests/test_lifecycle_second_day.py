"""`treg-worker lifecycle second-day`: the owner of a new team that called on one day only hears once, two
days later, while a comparison group picked by team id is recorded and never emailed."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update

from conftest import verified_session
from test_lifecycle_email import _signup, _user, c, resend  # noqa: F401

from treg import worker
from treg.application import lifecycle_email as lc
from treg.config import get_settings
from treg.domain import money
from treg.domain.catalog.store import load
from treg.email import JOBS
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import (
    ApiKeySpendDay, CallRecord, CallUsageDay, CreditBlock, LifecycleEmail, Membership, Org, User,
)

LAST = datetime(2026, 11, 10, 14, 3)
NOW = LAST + timedelta(days=2, minutes=5)
DAY = "2026-11-10"
TOOL = "tikhub.tiktok.search.videos"
NOTHING = {"sent": 0, "failed": 0, "skipped": 0, "comparison": 0}


@pytest.fixture
def groups(monkeypatch):
    """Every team is in the email group, unless a test puts it elsewhere."""
    where: dict[int, str] = {}
    monkeypatch.setattr(lc, "second_day_group", lambda org_id, *shares: where.get(org_id, "email"))
    return where


@pytest.fixture
def on(resend, groups, monkeypatch):
    monkeypatch.setattr(get_settings(), "lifecycle_second_day_enabled", True, raising=False)
    return resend


async def _set(model, where, **values) -> None:
    async with session_maker() as db:
        await db.execute(update(model).where(where).values(**values))
        await db.commit()


async def _add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


def _used(org_id: int, last: datetime = LAST, tool: str = TOOL, caller: str = "a@x.dev") -> CallUsageDay:
    return CallUsageDay(org_id=org_id, day=last.strftime("%Y-%m-%d"), user_email=caller, kind="call",
                        tool_name=tool, client="", calls=3, last_at=last)


async def _one_day_team(c, address: str = "a@x.dev", *, tool: str = TOOL, charged: bool = True) -> int:
    org_id = await _signup(c, address)
    await _set(Org, Org.id == org_id, created_at=LAST - timedelta(hours=1), first_call_at=LAST - timedelta(minutes=9))
    await _add(_used(org_id, tool=tool))
    if charged:
        await _add(ApiKeySpendDay(org_id=org_id, day=DAY, api_key_id=0, endpoint_id=tool, spent_micro=900, charges=3))
    return org_id


async def _owner(org_id: int, address: str = "a@x.dev") -> lc.Owner:
    return lc.Owner(org_id, "t", (await _user(owner=address)).id, address)


async def _rows() -> list[LifecycleEmail]:
    async with session_maker() as db:
        return list((await db.execute(select(LifecycleEmail).order_by(LifecycleEmail.id))).scalars().all())


async def test_off_by_default_sends_and_records_nothing(c, resend, groups):
    first = await _one_day_team(c)
    second = await _one_day_team(c, "b@x.dev")
    groups[second] = "comparison"
    fields = type(get_settings()).model_fields
    assert fields["lifecycle_second_day_enabled"].default is False
    assert fields["lifecycle_second_day_email_percent"].default == 50
    assert fields["lifecycle_second_day_comparison_percent"].default == 50
    assert await lc.run_second_day(now=NOW) == NOTHING
    assert await lc.run_second_day(now=NOW, dry_run=True) == {
        "dry_run": True, "due_in_a_day": 2, "email": 1, "comparison": 1, "outside": 0}
    assert resend["sent"] == [] and await _rows() == [] and first != second


async def test_the_owner_reads_the_approved_text_once(c, on):
    org_id = await _one_day_team(c)
    assert await lc.run_second_day(now=NOW) == {**NOTHING, "sent": 1}
    (sent,) = on["sent"]
    user_id = (await _user(owner="a@x.dev")).id
    unsubscribe = lc.unsubscribe_url(user_id)
    assert sent["to"] == ["a@x.dev"] and sent["subject"] == "One more thing your agent can do"
    base = get_settings().public_url.rstrip("/")
    assert sent["text"] == (
        "Your agent used treg two days ago to get data from social media. Your team still has most of its credit.\n\n"
        "Here is something to try next: ask your agent to compare what people say about one topic on two social "
        f"networks.\n\nOpen treg: {base}/app\n\n"
        "Was it not what you needed? Just reply and tell us what was missing.\n\n"
        f"You get this because you own a team on treg.\nUnsubscribe: {unsubscribe}")
    assert "Was it not what you needed?" in sent["html"] and ">Open treg</a>" in sent["html"]
    assert sent["headers"]["List-Unsubscribe"] == f"<{unsubscribe}>"
    assert sent["http"]["idempotency-key"] == f"lifecycle/second_day/1/{user_id}"
    assert await lc.run_second_day(now=NOW + timedelta(minutes=5)) == NOTHING and len(on["sent"]) == 1
    (row,) = await _rows()
    assert (row.org_id, row.flow, row.step, row.message_id) == (org_id, "second_day", 1, "em_1")


async def test_the_comparison_group_is_recorded_and_never_emailed(c, on, groups):
    org_id = await _one_day_team(c)
    outside = await _one_day_team(c, "b@x.dev")
    groups.update({org_id: "comparison", outside: "outside"})
    assert await lc.run_second_day(now=NOW) == {**NOTHING, "comparison": 1}
    (row,) = await _rows()
    assert (row.org_id, row.step, row.message_id) == (org_id, 0, None)
    groups[org_id] = "email"   # even if it moved
    assert await lc.run_second_day(now=NOW) == NOTHING and on["sent"] == []


def test_the_two_shares_pick_stable_separate_groups():
    ids = range(1, 5001)
    base, more = ([lc.second_day_group(i, *shares) for i in ids] for shares in ((20, 20), (50, 50)))
    assert all(b == a or a == "outside" for a, b in zip(base, more)) and "outside" not in more
    for name in ("comparison", "email"):
        assert 0.17 < base.count(name) / len(ids) < 0.23
    assert {lc.second_day_group(i, 0, 0) for i in ids} == {"outside"}
    assert [lc.second_day_group(i, 100, 20) == "comparison" for i in ids] == [g == "comparison" for g in base]


_BEFORE = LAST - timedelta(days=1)


@pytest.mark.parametrize("values", [
    {"suspended": True}, {"demo": True}, {"first_call_at": None}, {"balance_micro": 899_999},
    {"first_call_at": _BEFORE}, {"created_at": LAST - timedelta(days=30)},
], ids=lambda v: next(iter(v)))
async def test_a_team_in_another_state_is_left_alone(c, on, values):
    org_id = await _one_day_team(c)
    await _set(Org, Org.id == org_id, **values)
    assert await lc.run_second_day(now=NOW) == NOTHING and on["sent"] == [] and await _rows() == []


@pytest.mark.parametrize("values", [
    {"suspended": True}, {"demo": True}, {"email_verified_at": None}, {"is_superadmin": True},
    {"lifecycle_email_off_at": LAST},
], ids=lambda v: next(iter(v)))
async def test_an_owner_who_cannot_be_emailed_is_left_alone(c, on, values):
    org_id = await _one_day_team(c)
    owner = await _owner(org_id)
    await _set(User, User.id == owner.user_id, **values)
    assert await lc.run_second_day(now=NOW) == NOTHING and on["sent"] == []
    assert await lc._claim_second_day(owner, 1, NOW) is None   # changed between the scan and the send


async def _buys(org_id):
    async with session_maker() as db:
        await money.topup(db, org_id, 10_000_000, f"pi_{org_id}")
        await db.commit()


async def _credit_held_back(org_id):
    await _set(CreditBlock, CreditBlock.org_id == org_id, kind="referral")


async def _spent(org_id):
    await _set(Org, Org.id == org_id, balance_micro=500_000)


async def _heard_lately(org_id):
    await _add(LifecycleEmail(user_id=(await _user(owner="a@x.dev")).id, org_id=org_id, flow=lc.REFUSED_FLOW, step=1,
                              message_id="em", created_at=NOW - timedelta(days=6)))


@pytest.mark.parametrize("change", [_buys, _credit_held_back, _spent, _heard_lately])
async def test_a_change_counts_in_the_scan_and_again_at_the_send(c, on, change):
    org_id = await _one_day_team(c)
    owner = await _owner(org_id)
    await change(org_id)
    assert await lc.run_second_day(now=NOW) == NOTHING and on["sent"] == []
    assert await lc._claim_second_day(owner, 1, NOW) is None


async def test_an_older_lifecycle_email_does_not_count(c, on):
    org_id = await _one_day_team(c)
    await _heard_lately(org_id)
    await _set(LifecycleEmail, LifecycleEmail.org_id == org_id, created_at=NOW - timedelta(days=8))
    assert (await lc.run_second_day(now=NOW))["sent"] == 1


async def test_a_team_that_called_on_two_days_is_left_alone(c, on):
    org_id = await _one_day_team(c)
    await _add(_used(org_id, LAST - timedelta(days=1), tool="other"))
    assert await lc.run_second_day(now=NOW) == NOTHING


@pytest.mark.parametrize("group", ["email", "comparison"])
async def test_a_call_not_yet_counted_stops_it_just_before_the_send(c, on, groups, group):
    org_id = await _one_day_team(c)
    groups[org_id] = group
    await _add(CallRecord(org_id=org_id, user_email="agent@x.dev", tool_name="x", method="POST", path="/call/x",
                          status_code=200, created_at=NOW - timedelta(minutes=1)))
    assert await lc.run_second_day(now=NOW) == {**NOTHING, "skipped": 1}
    assert on["sent"] == [] and await _rows() == []


async def test_a_blocked_email_domain_is_left_alone(c, on, monkeypatch):
    await _one_day_team(c)
    monkeypatch.setattr(get_settings(), "blocked_email_domains", "x.dev", raising=False)
    assert await lc.run_second_day(now=NOW) == NOTHING


async def _second_team(c, **values) -> int:
    r = await c.post("/orgs", json={"name": "second"}, headers=await verified_session(c, "a@x.dev"))
    assert r.status_code == 200, r.text
    await _set(Org, Org.id == r.json()["org_id"], **{"created_at": LAST, **values})
    return r.json()["org_id"]


@pytest.mark.parametrize(("values", "sent"), [
    ({}, 1), ({"first_call_at": LAST - timedelta(days=5)}, 0), ({"suspended": True}, 0)])
async def test_an_owner_with_another_team_in_use_is_left_alone(c, on, values, sent):
    await _one_day_team(c)
    await _second_team(c, **values)
    assert (await lc.run_second_day(now=NOW))["sent"] == sent


async def test_one_person_gets_one_email_for_two_teams(c, on, monkeypatch):
    first = await _one_day_team(c)
    second = await _second_team(c, first_call_at=LAST)
    await _add(CreditBlock(id="b2", org_id=second, kind="promotional", amount_micro=1, remaining_micro=1),
               _used(second))
    monkeypatch.setattr(lc, "_no_other_team", lambda: Org.id.is_not(None))
    assert await lc.run_second_day(now=NOW) == {**NOTHING, "sent": 1}
    assert [r.org_id for r in await _rows()] == [first]


async def test_a_first_owner_who_opted_out_is_not_replaced_by_the_next(c, on):
    org_id = await _one_day_team(c)
    await _signup(c, "second@x.dev")
    await _add(Membership(org_id=org_id, user_id=(await _user(owner="second@x.dev")).id, role="owner", token_hash="h2"))
    await _set(User, User.email == "a@x.dev", lifecycle_email_off_at=LAST)
    assert await lc.run_second_day(now=NOW) == NOTHING


@pytest.mark.parametrize(("after", "due"), [
    (timedelta(days=2), True), (timedelta(days=2, minutes=11), True),
    (timedelta(days=2, minutes=-1), False), (timedelta(days=2, minutes=12), False), (timedelta(days=3), False)])
async def test_it_goes_only_while_two_days_ago_is_true_in_every_time_zone(c, on, after, due):
    await _one_day_team(c)
    assert lc._due(LAST, LAST + after) is due
    assert (await lc.run_second_day(now=LAST + after))["sent"] == due


@pytest.mark.parametrize(("tool", "charged", "did"), [
    (TOOL, True, "social"), (TOOL, False, None), ("acme-private-crm", True, None),
    ("google-analytics.data.report.run", True, None)])
async def test_only_a_charged_public_catalog_tool_is_described(c, on, tool, charged, did):
    await _one_day_team(c, tool=tool, charged=charged)
    await lc.run_second_day(now=NOW)
    (sent,) = on["sent"]
    assert f"two days ago to {JOBS[did][0]}." in sent["text"] and f"ask your agent to {JOBS[did][1]}." in sent["text"]
    assert tool not in sent["text"] + sent["html"]


def test_every_kind_has_words_and_no_own_account_tool_has_a_kind():
    kinds = {row["id"]: lc._kind(row["id"]) for row in load().endpoints}
    assert set(kinds.values()) == set(JOBS)
    assert not [i for i, kind in kinds.items() if kind and load().by_id[i]["scope"] == "own_account"]


async def test_a_refused_send_keeps_its_team_in_the_result_and_is_not_tried_again(c, on):
    org_id = await _one_day_team(c)
    on["fail"] = True
    assert await lc.run_second_day(now=NOW) == {**NOTHING, "failed": 1}
    on["fail"] = False
    assert await lc.run_second_day(now=NOW + timedelta(minutes=5)) == NOTHING and on["sent"] == []
    (row,) = await _rows()
    assert (row.org_id, row.step, row.message_id) == (org_id, 1, None)
    result = await lc.second_day_results(now=NOW + timedelta(days=9))
    assert result["weeks"][0]["email"]["teams"] == 1 and result["email_not_accepted"] == 1


@pytest.mark.parametrize("caller", ["colleague@x.dev", "bot@agents.treg.local"])
async def test_what_another_member_did_is_never_said(c, on, caller):
    org_id = await _one_day_team(c)
    await _add(_used(org_id, LAST - timedelta(minutes=5), tool="crm", caller=caller))
    await lc.run_second_day(now=NOW)
    (sent,) = on["sent"]
    assert "two days ago to call a tool." in sent["text"] and JOBS["social"][0] not in sent["text"]


async def test_a_run_that_scanned_before_another_run_sent_does_not_send_again(c, on):
    owner = await _owner(await _one_day_team(c))
    assert await lc._claim_second_day(owner, 1, NOW) is not None
    assert await lc._claim_second_day(owner, 1, NOW) is None
    assert await lc.run_second_day(now=NOW) == NOTHING and on["sent"] == []


async def test_a_run_stops_at_its_limit(c, on):
    for i in range(3):
        await _one_day_team(c, f"p{i}@x.dev")
    assert (await lc.run_second_day(now=NOW, limit=2))["sent"] == 2
    assert (await lc.run_second_day(now=NOW, limit=2))["sent"] == 1


async def _recorded(org_id: int, step: int, at: datetime, *days_after: int) -> None:
    await _add(LifecycleEmail(user_id=org_id, org_id=org_id, flow=lc.SECOND_DAY_FLOW, step=step, created_at=at,
                              message_id="em" if step else None),
               *(_used(org_id, at.replace(hour=23) + timedelta(days=d)) for d in days_after))


async def test_the_result_counts_whole_days_and_waits_until_they_are_over(c):
    ids = [await _signup(c, f"p{i}@x.dev") for i in range(5)]
    for org_id, step, days in zip(ids, (1, 1, 1, 0, 0), ((0,), (7,), (8,), (-1,), ())):
        await _recorded(org_id, step, NOW, *days)
    over = NOW.replace(hour=0, minute=0) + timedelta(days=8)
    assert (await lc.second_day_results(now=over - timedelta(minutes=1)))["weeks"] == []
    assert await lc.second_day_results(now=over) == {
        "weeks": [{"week": "2026-W46", "email": {"teams": 3, "came_back": 2},
                   "comparison": {"teams": 2, "came_back": 0}, "difference_points": 66.7}],
        "difference_points": 66.7, "email_not_accepted": 0}


async def test_weeks_are_compared_apart_and_then_combined(c):
    """Pooled, the first week's many quiet comparison teams would look like an effect of the email."""
    ids = iter([await _signup(c, f"p{i}@x.dev") for i in range(9)])
    for week, step, came_back in ((0, 1, [0]), (0, 0, [0, 0, 0, 0]), (1, 1, [1, 1]), (1, 0, [1]), (2, 1, [1])):
        for back in came_back:
            await _recorded(next(ids), step, NOW + timedelta(weeks=week), *([1] if back else []))
    result = await lc.second_day_results(now=NOW + timedelta(days=60))
    assert [w["difference_points"] for w in result["weeks"]] == [0.0, 0.0, None]
    assert result["difference_points"] == 0.0


async def test_the_worker_commands_print_their_counts(c, on, monkeypatch, capsys):
    async def schema_ok():
        return None

    monkeypatch.setattr(infra_db, "verify_db", schema_ok)
    for call, said in (
        (worker._lifecycle_second_day(argparse.Namespace(limit=5, dry_run=False)), NOTHING),
        (worker._lifecycle_second_day_results(argparse.Namespace()), await lc.second_day_results())):
        assert await call == 0
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == said
