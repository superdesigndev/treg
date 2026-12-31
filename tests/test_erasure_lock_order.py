"""The erasures of a team, its audit batches and its deletion wait for each other in one order (`infra/team_guard.py`),
so none ends as the victim of a deadlock. PostgreSQL only: SQLite has one writer."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from treg import audit
from treg.application import call_data_erasure, evidence_retention
from treg.application.call import idempotency
from treg.config import get_settings
from treg.domain.governance import call_object_jobs as jobs
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord, CallObjectPending, CallRecord
from treg.timeutil import utcnow_naive
from test_call_object_worker import bucket  # noqa: F401
from test_call_objects import no_bucket  # noqa: F401
from test_old_calls import call, clickhouse_login, store, team  # noqa: F401

A, B = "a" * 32, "b" * 32
pytestmark = pytest.mark.skipif(not get_settings().database_url.startswith("postgresql"), reason="SQLite has one writer")


async def while_erasing(team: int, monkeypatch, other) -> None:
    """Erase the call A, and run `other` from the moment the erasure holds its guard."""
    plan = await call_data_erasure.dry_run(team, [A])
    assert plan.errors == []
    real, others = idempotency.erase_replays, []

    async def then(*args):
        others.append(asyncio.create_task(other()))
        await asyncio.sleep(0.4)        # it has taken what it can get, and waits
        return await real(*args)
    monkeypatch.setattr(idempotency, "erase_replays", then)
    async with asyncio.timeout(20):
        result = await call_data_erasure.execute(team, [A], plan.fingerprint)
        await asyncio.gather(*others)
    assert result.errors == []


@pytest.mark.parametrize("with_bucket", ["bucket", "no_bucket"])
async def test_two_erasures_of_a_team(clients, team, request, monkeypatch, with_bucket):
    """As the worker's look at a deleted call and `erase-archive` do, beside `erase-call-data`."""
    request.getfixturevalue(with_bucket)
    await store(call(team, 5, call_ref=A, archive_key_hash="k"), call(team, 5, call_ref=B, archive_key_hash="k"))

    async def other():
        async with session_maker() as db:
            await evidence_retention.erase_for_calls(db, team, evidence=[], unlink=[B], trim=[])
            await db.commit()
    await while_erasing(team, monkeypatch, other)
    async with session_maker() as db:
        assert set((await db.execute(select(CallRecord.archive_key_hash))).scalars()) == {None}


async def test_an_erasure_and_an_audit_batch_with_the_calls_task(clients, team, bucket, monkeypatch):
    """The writer hides a batch that fails, and writes its rows again one by one."""
    write, written = audit._write_batch, []

    async def seen(rows):
        written.append((len(rows), await write(rows)))
        return written[-1][1]
    monkeypatch.setattr(audit, "_write_batch", seen)
    await store(call(team, 5, call_ref=A), AsyncTaskRecord(
        call_id=A, org_id=team, provider="video", endpoint_id="video.make", reserved_micro=5, next_check_at=utcnow_naive(),
        status="settled", settled_micro=4, settlement_basis={"terms": {"method": "POST", "request": {"prompt": "someone"}}}))

    async def other():
        for ref, more in ((A, {"async_submission": True}), (B, {"telemetry": {"request_text": "q=1"}})):
            audit.record_call(org_id=team, user_email="a", tool_name="x", method="GET", path="/", status_code=200,
                              **{**more, "telemetry": {"call_ref": ref, **more.get("telemetry", {})}})
        await audit.drain()
    await while_erasing(team, monkeypatch, other)
    assert written == [(2, True)]
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord.call_ref).where(CallRecord.tool_name == "x")
                                 .order_by(CallRecord.call_ref))).scalars().all() == [A, B]
        assert "someone" not in str((await db.execute(select(AsyncTaskRecord.settlement_basis))).scalar_one())


async def test_the_queue_of_a_team_goes_in_the_order_in_which_deletes_enter_it(clients, team):
    for ref in (B, A):
        async with session_maker() as db:
            await jobs.queue_deletes(db, org_id=team, call_refs=[ref])
            await db.commit()

    async def drop():
        async with session_maker() as db:
            await jobs.drop_team(db, team)
            await db.commit()
    async with asyncio.timeout(20), session_maker() as db:
        await jobs.queue_deletes(db, org_id=team, call_refs=[A])
        dropping = asyncio.create_task(drop())
        await asyncio.sleep(0.4)
        await jobs.queue_deletes(db, org_id=team, call_refs=[B])
        await db.commit()
    await dropping
    async with session_maker() as db:
        assert (await db.execute(select(CallObjectPending))).first() is None
