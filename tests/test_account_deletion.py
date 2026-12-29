"""Deleting an account through the staff routes: plan, suspend, delete."""

from __future__ import annotations

import inspect
from datetime import datetime

import pytest
from conftest import delete_account, verified_signup
from sqlmodel import SQLModel, select

from treg import models as m
from treg.application import account_deletion
from treg.config import get_settings
from treg.domain.governance import teams
from treg.infra.db import session_maker
from treg.models import (
    CallUsageDay,
    AdClickStash, ApiKey, CallRecord, CreditBlock, Invite, LifecycleEmail, Membership, OAuthGrant,
    OAuthRefresh, Org, Referral, SearchLog, ShowcaseApp, ShowcaseVote, SignupPromoClaim, User,
)
from treg.timeutil import utcnow_naive

ADMIN = {"X-Treg-Token": "sa-token"}


@pytest.fixture
def c(clients, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_token", "sa-token")
    clients.headers.pop("X-Treg-Token", None)
    return clients


async def _person(c, email):
    """-> (user id, token, own team's id)"""
    body = (await verified_signup(c, json={"email": email})).json()
    made = (await c.post("/orgs", headers={"X-Treg-Token": body["token"]}, json={"name": email.split("@")[0]})).json()
    async with session_maker() as db:
        uid = (await db.execute(select(User.id).where(User.email == email))).scalar_one()
        for org_id in (await db.execute(select(Membership.org_id).where(
                Membership.user_id == uid, Membership.org_id != made["org_id"]))).scalars().all():
            await teams.cascade_delete_org(await db.get(Org, org_id), db)
        await db.commit()
    return uid, made["token"], made["org_id"]


async def _add(*rows):
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


async def _join(org_id, user_id, role):
    await _add(Membership(org_id=org_id, user_id=user_id, role=role, token_hash=""))


async def _plan(c, user_id):
    r = await c.get(f"/admin/users/{user_id}/deletion-plan", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


async def _all(model):
    async with session_maker() as db:
        return (await db.execute(select(model))).scalars().all()


async def _suspend(c, user_id, *org_ids):
    for path in (f"/admin/users/{user_id}", *(f"/admin/orgs/{o}" for o in org_ids)):
        assert (await c.post(f"{path}/suspend", headers=ADMIN, json={"value": True})).status_code == 200


def test_every_row_that_names_a_person_is_deleted_or_kept_on_purpose():
    decided = {(model.__name__, column) for model, column in
               (*account_deletion.ACCOUNT_ROWS, *account_deletion.HANDLED_ROWS, *account_deletion.KEPT_ROWS)}
    found = set()
    for name, obj in vars(m).items():
        if not (inspect.isclass(obj) and issubclass(obj, SQLModel) and getattr(obj, "__table__", None) is not None):
            continue
        for column in obj.__table__.columns:
            if column.name == "user_id" or any(fk.column.table.name == "user" for fk in column.foreign_keys):
                found.add((name, column.name))
    assert found == decided, (
        "decide what an account deletion does with these columns in application/account_deletion.py: "
        f"{sorted(found ^ decided)}")


async def test_the_account_goes_with_its_own_team_and_everything_of_theirs(c):
    uid, token, own = await _person(c, "omar@x.dev")
    other, _, theirs = await _person(c, "carol@x.dev")
    agent = await c.post(f"/orgs/{own}/agents", headers={"X-Treg-Token": token}, json={"name": "deploy"})
    assert agent.status_code == 200, agent.text
    await _join(theirs, uid, "member")
    await _add(
        Referral(code="omar", referrer_user_id=uid, referred_user_id=other, referred_org_id=theirs),
        OAuthRefresh(token_hash="h", family_id="fam", client_id="cl", user_id=uid, org_id=theirs,
                     expires_at=utcnow_naive()),
        LifecycleEmail(user_id=uid, org_id=own, flow="f", step=1),
        Invite(org_id=theirs, email="omar@x.dev", code_hash="a"),
        Invite(org_id=theirs, email="else@x.dev", code_hash="b"),
        AdClickStash(email="omar@x.dev", raw_cookie="g"),
        SearchLog(query="q", org_id=own, user_email="omar@x.dev"),
        CallRecord(org_id=own, user_email="omar@x.dev", tool_name="t", method="GET", path="/x", status_code=200),
    )
    await _add(ShowcaseApp(id=1, org_id=theirs, submitted_by=uid))
    await _add(ShowcaseVote(app_id=1, user_id=uid), ShowcaseVote(app_id=1, user_id=other))
    plan = await _plan(c, uid)
    assert [t["org_id"] for t in plan["teams"]] == [own]
    assert sorted(x["machine"] for x in plan["teams"][0]["members"]) == [False, True]
    assert plan["teams"][0]["last_call_at"]
    assert plan["kept_teams"] == [{"org_id": theirs, "new_owner_user_id": None}]
    assert len(plan["agent_user_ids"]) == 1

    r = await delete_account(c, uid, ADMIN)
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted_user": uid, "deleted_empty_orgs": [own]}
    assert {u.id for u in await _all(User)} & {uid, *plan["agent_user_ids"]} == set()
    assert {o.id for o in await _all(Org)} & {own, theirs} == {theirs}
    assert [x.user_id for x in await _all(Membership) if x.org_id == theirs] == [other]
    for model in (Referral, OAuthRefresh, OAuthGrant, LifecycleEmail, AdClickStash, SearchLog):
        assert await _all(model) == [], model.__name__
    assert [i.email for i in await _all(Invite)] == ["else@x.dev"]
    assert [(a.org_id, a.submitted_by) for a in await _all(ShowcaseApp)] == [(theirs, None)]
    assert [v.user_id for v in await _all(ShowcaseVote)] == [other]
    assert uid in {claim.user_id for claim in await _all(SignupPromoClaim)}
    assert (await c.get(f"/admin/users/{uid}/deletion-plan", headers=ADMIN)).status_code == 404
    again = await c.delete(f"/admin/users/{uid}", headers=ADMIN, params={"fingerprint": plan["fingerprint"]})
    assert again.status_code == 404


async def test_the_last_call_of_a_team_that_left_the_call_records_is_still_shown(c):
    user_id, _, org_id = await _person(c, "idle@example.test")
    at = datetime(2026, 1, 2, 3)
    await _add(CallUsageDay(org_id=org_id, day="2026-01-02", user_email="idle@example.test", kind="call",
                            tool_name="t", client="", calls=1, last_at=at))
    assert (await _plan(c, user_id))["teams"][0]["last_call_at"] == at.isoformat()


async def test_nothing_goes_until_the_account_and_its_teams_are_suspended(c):
    uid, _, own = await _person(c, "omar@x.dev")
    plan = await _plan(c, uid)
    params = {"fingerprint": plan["fingerprint"]}
    path = f"/admin/users/{uid}"
    assert (await c.delete(path, headers=ADMIN)).status_code == 422
    for suspended in ([], [path]):
        for target in suspended:
            await c.post(f"{target}/suspend", headers=ADMIN, json={"value": True})
        r = await c.delete(path, headers=ADMIN, params=params)
        assert r.status_code == 409 and r.json()["detail"]["error"] == "not_suspended"
    async with session_maker() as db:
        assert (await db.get(Org, own)).archive_opt_out_at is None
    await _suspend(c, uid, own)
    assert (await c.delete(path, headers=ADMIN, params=params)).status_code == 200


async def test_a_member_who_joined_after_the_review_stops_it(c):
    uid, _, own = await _person(c, "omar@x.dev")
    other, *_ = await _person(c, "carol@x.dev")
    plan = await _plan(c, uid)
    await _suspend(c, uid, own)
    await _join(own, other, "member")
    r = await c.delete(f"/admin/users/{uid}", headers=ADMIN, params={"fingerprint": plan["fingerprint"]})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "plan_changed"
    assert r.json()["detail"]["plan"]["kept_teams"] == [{"org_id": own, "new_owner_user_id": other}]
    async with session_maker() as db:
        assert await db.get(Org, own) is not None and await db.get(User, uid) is not None


async def test_the_most_senior_person_left_becomes_owner_not_the_earliest(c):
    uid, _, own = await _person(c, "omar@x.dev")
    viewer, *_ = await _person(c, "early@x.dev")
    admin, *_ = await _person(c, "admin@x.dev")
    await _join(own, viewer, "viewer")
    await _join(own, admin, "admin")
    assert (await delete_account(c, uid, ADMIN)).status_code == 200
    roles = {x.user_id: x.role for x in await _all(Membership) if x.org_id == own}
    assert roles == {viewer: "viewer", admin: "owner"}


async def test_unspent_paid_credit_is_shown_and_a_super_admin_is_blocked(c):
    uid, _, own = await _person(c, "omar@x.dev")
    await _add(CreditBlock(id="1" * 32, org_id=own, kind="purchased", amount_micro=9_000_000,
                           remaining_micro=7_000_000, stripe_payment_intent="pi_test"))
    assert (await _plan(c, uid))["teams"][0]["paid_credit_micro"] == 7_000_000
    await c.post(f"/admin/users/{uid}/superadmin", headers=ADMIN, json={"value": True})
    r = await delete_account(c, uid, ADMIN)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "blocked"


async def test_a_busy_team_rolls_the_deletion_back_whole(c, monkeypatch):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks: Postgres only")
    monkeypatch.setitem(account_deletion._LIMITS, "lock_timeout", "300ms")
    uid, _, own = await _person(c, "omar@x.dev")
    plan = await _plan(c, uid)
    await _suspend(c, uid, own)
    params = {"fingerprint": plan["fingerprint"]}
    keys = len(await _all(ApiKey))
    async with session_maker() as busy:
        await busy.execute(select(Membership).where(Membership.org_id == own).with_for_update())
        r = await c.delete(f"/admin/users/{uid}", headers=ADMIN, params=params)
        assert r.status_code == 503 and r.json()["detail"]["error"] == "deletion_unfinished"
        await busy.rollback()
    async with session_maker() as db:
        assert await db.get(User, uid) is not None and await db.get(Org, own) is not None
    assert len(await _all(ApiKey)) == keys
    assert (await c.delete(f"/admin/users/{uid}", headers=ADMIN, params=params)).status_code == 200
