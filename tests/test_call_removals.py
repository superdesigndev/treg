"""`callrecordremoval` lists the call records deleted or erased here, for copies kept elsewhere."""

from __future__ import annotations

from conftest import delete_account
import pytest
from sqlalchemy import func, select

from treg.application import call_data_erasure, evidence_retention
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
    r = await delete_account(clients, user_id, {"X-Treg-Token": "sa-token"})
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


_STORED = {"path": "https://api.example.test/people?name=someone", "params_hash": "p",
           "error_request": "GET /people?name=someone", "archive_key_hash": "k"}


async def test_an_erasure_lists_the_unlinked_and_trimmed_calls_only(clients, org_id):
    for ref in ("evidence-only", "unlinked", "trimmed", "untouched"):
        await _add_call(org_id, ref, **_STORED)
    async with session_maker() as db:
        counts = await evidence_retention.erase_for_calls(
            db, org_id, evidence=["evidence-only", "unlinked", "trimmed"],
            unlink=["trimmed", "unlinked"], trim=["trimmed"])
        await db.commit()
    assert counts == (3, 2, 1)
    assert await _removals() == [(org_id, "trimmed", True), (org_id, "unlinked", False)]


async def test_an_erasure_of_error_evidence_alone_lists_nothing(clients, org_id):
    await _add_call(org_id, "a", **_STORED)
    async with session_maker() as db:
        assert await evidence_retention.erase_for_calls(
            db, org_id, evidence=["a"], unlink=[], trim=[]) == (1, 0, 0)
        await db.commit()
    assert await _removals() == []
    async with session_maker() as db:       # the same call, once its archive pointers go too
        await evidence_retention.erase_for_calls(db, org_id, evidence=["a"], unlink=["a"], trim=[])
        await db.commit()
    assert await _removals() == [(org_id, "a", False)]


async def test_an_erasure_that_rolls_back_lists_nothing(clients, org_id):
    await _add_call(org_id, "a", **_STORED)
    async with session_maker() as db:
        await evidence_retention.erase_for_calls(db, org_id, evidence=["a"], unlink=["a"], trim=["a"])
        assert (await db.execute(select(func.count()).select_from(CallRecordRemoval))).scalar_one() == 1
        await db.rollback()
    assert await _removals() == []


async def test_a_dry_run_lists_nothing_and_the_erasure_it_allows_lists_the_call(clients, org_id):
    await _add_call(org_id, "a", **_STORED)
    plan = await call_data_erasure.dry_run(org_id, ["a"])
    assert plan.errors == [] and await _removals() == []
    refused = await call_data_erasure.execute(org_id, ["a"], "another fingerprint")
    assert refused.errors and await _removals() == []
    result = await call_data_erasure.execute(org_id, ["a"], plan.fingerprint)
    assert result.errors == [] and await _removals() == [(org_id, "a", True)]
