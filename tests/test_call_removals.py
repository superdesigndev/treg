"""`callrecordremoval` lists the call records deleted or erased here, for copies kept elsewhere."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from treg.domain.governance import teams
from treg.infra.db import session_maker
from treg.models import CallRecord, CallRecordRemoval, Membership, Org


async def _removals() -> list[tuple[int, str | None, bool]]:
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecordRemoval).order_by(CallRecordRemoval.id))).scalars().all()
    assert all(row.created_at is not None for row in rows)
    return [(row.org_id, row.call_ref, row.trimmed) for row in rows]


@pytest.fixture
async def org_id(clients) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _add_call(org_id: int, ref: str, **fields) -> None:
    async with session_maker() as db:
        db.add(CallRecord(org_id=org_id, user_email="member@example.test", tool_name="echo", method="GET",
                          status_code=200, call_ref=ref, **{"path": "https://api.example.test", **fields}))
        await db.commit()


async def test_a_deleted_team_is_listed_once_and_outlives_the_team(clients, org_id):
    await _add_call(org_id, "a")
    await _add_call(org_id, "b")
    made = (await clients.post("/orgs", json={"name": "Goes away"})).json()
    await _add_call(made["org_id"], "c")
    gone = await clients.request("DELETE", f"/orgs/{made['org_id']}", params={"confirm": made["org"]},
                                 headers={"X-Treg-Token": made["token"]})
    assert gone.status_code == 200, gone.text
    assert await _removals() == [(made["org_id"], None, False)]


async def test_deleting_a_person_lists_each_team_it_empties(clients, org_id, monkeypatch):
    from treg.config import get_settings
    second = (await clients.post("/orgs", json={"name": "Second team"})).json()["org_id"]
    async with session_maker() as db:
        user_id = (await db.execute(select(Membership.user_id).where(Membership.org_id == org_id))).scalar_one()
    monkeypatch.setattr(get_settings(), "admin_token", "sa-token")
    r = await clients.delete(f"/admin/users/{user_id}", headers={"X-Treg-Token": "sa-token"})
    assert r.status_code == 200 and sorted(r.json()["deleted_empty_orgs"]) == sorted([org_id, second])
    assert sorted(await _removals()) == sorted([(org_id, None, False), (second, None, False)])


async def test_a_team_deletion_that_rolls_back_lists_nothing(clients, org_id):
    async with session_maker() as db:
        await teams.cascade_delete_org(await db.get(Org, org_id), db)
        assert (await db.execute(select(func.count()).select_from(CallRecordRemoval))).scalar_one() == 1
        await db.rollback()
    assert await _removals() == []
    async with session_maker() as db:
        assert await db.get(Org, org_id) is not None
