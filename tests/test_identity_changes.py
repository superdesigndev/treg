"""Which committed writes are announced as a change to who a caller is (`domain.identity.changes`)."""

from __future__ import annotations

import pytest
from sqlalchemy import bindparam, delete, select, text, update

from treg.domain.identity import changes
from treg.infra import db
from treg.models import ApiKey, EnterpriseSSO, Membership, Org, Tool, User
from treg.timeutil import utcnow_naive


@pytest.fixture
def announced(monkeypatch):
    seen: list[frozenset] = []
    monkeypatch.setattr(changes, "_listeners", [seen.append])
    return seen


ORG, KEY, USER, MEMBER = (frozenset({(kind, 7)}) for kind in ("org", "key", "user", "membership"))
EVERY = frozenset({changes.EVERY_ROW})


@pytest.mark.parametrize(("statement", "rows"), [
    (update(Org).where(Org.id == 7, Org.first_call_at.is_(None)).values(first_call_at=utcnow_naive()), ORG),
    (update(Org).where(Org.id == 7).values(balance_micro=0, stripe_default_pm=None), ORG),
    (update(Membership).where(Membership.id == 7).values(role="owner"), MEMBER),
    (update(ApiKey).where(ApiKey.state == "active", ApiKey.id == 7)
     .values(default_generation=ApiKey.default_generation + 1), KEY),
    (update(User).where(User.id == 7).values(token_version=User.token_version + 1), USER),
    (update(User.__table__).where(User.__table__.c.id == 7).values(suspended=True), USER),
    (select(User).from_statement(update(User).where(User.id == 7).values(suspended=True).returning(User)), USER),
    (update(EnterpriseSSO).where(EnterpriseSSO.org_id == 7).values(enforced=True), ORG),
    (delete(ApiKey).where(ApiKey.id == 7), KEY),
    (update(Org).where(Org.id.in_([7])).values(archive_opt_out_at=utcnow_naive()), EVERY),
    (update(Org).where((Org.id == 7) | (Org.id == 8)).values(suspended=True), EVERY),
    (update(Membership).where(Membership.org_id == 7).values(daily_spend_cap_micro=None), EVERY),
    (update(User).values(suspended=False), EVERY),
    (update(Org).where(Org.id == 7, text("demo = demo OR demo = demo")).values(suspended=False), EVERY),
], ids=lambda value: str(value)[:60] if not isinstance(value, frozenset) else "")
async def test_a_bulk_write_of_who_a_caller_is_is_announced_at_commit(clients, announced, statement, rows):
    async with db.session_maker() as s:
        await s.execute(statement)
        assert announced == []
        await s.commit()
    assert announced == [rows]


async def test_an_id_given_at_execution_is_announced_as_every_row(clients, announced):
    async with db.session_maker() as s:
        await s.execute(update(Org).where(Org.id == bindparam("oid", value=7)).values(suspended=True), {"oid": 8})
        await s.commit()
    assert announced == [EVERY]


async def test_a_released_savepoint_announces_nothing_until_the_outer_commit(clients, announced):
    async with db.session_maker() as s:
        async with s.begin_nested():
            await s.execute(update(Org).where(Org.id == 7).values(suspended=True))
        assert announced == []
        await s.commit()
    assert announced == [ORG]


@pytest.mark.parametrize("statement", [
    update(Org).where(Org.id == 1).values(balance_micro=Org.balance_micro - 1, spent_today_micro=1),
    update(Membership).where(Membership.id == 1).values(calls_today=1),
    update(ApiKey).where(ApiKey.id == 1).values(last_used_at=utcnow_naive()),
    update(User).where(User.id == 1).values(id=User.id),
    update(User.__table__).where(User.__table__.c.id == 1).values(id=User.__table__.c.id),
    update(User).where(User.id == 1).values(token_version=User.token_version),
    update(Tool).where(Tool.id == 1).values(name="x"),
], ids=str)
async def test_the_writes_of_ordinary_traffic_announce_nothing(clients, announced, statement):
    async with db.session_maker() as s:
        await s.execute(statement)
        await s.commit()
    assert announced == []


async def test_a_change_to_one_row_names_that_row(clients, announced):
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    async with db.session_maker() as s:
        org = await s.get(Org, org_id)
        org.balance_micro += 1
        await s.commit()
        assert announced == []
        org.suspended = True
        await s.rollback()
        assert announced == []
        (await s.get(Org, org_id)).suspended = True
        await s.commit()
    assert announced == [frozenset({("org", org_id)})]
