"""The erasures of a team, its audit batches and its deletion wait for each other in one order (`infra/team_guard.py`),
so none ends as the victim of a deadlock. PostgreSQL only: SQLite has one writer."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from treg.application import call_data_erasure, evidence_retention
from treg.application.call import idempotency
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import CallRecord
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
