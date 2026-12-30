"""Retention drops whole weeks of the partitioned `callrecord` (`call_record_partitions.drop_expired`).
PostgreSQL only.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from treg import audit
from treg.application import call_record_partitions as partitions
from treg.application import evidence_retention
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import db
from treg.models import CallRecord, Org
from treg.timeutil import utcnow_naive
from tests.test_alembic_baseline import _drop_everything, _upgrade_to

WEEKS = 5


def _monday(offset: int) -> datetime:
    day = partitions._week(utcnow_naive().date(), offset)
    return datetime(day.year, day.month, day.day)


def _name(offset: int) -> str:
    return partitions._name(_monday(offset))


async def _run(*statements: str, **params) -> None:
    async with db.session_maker() as session:
        for statement in statements:
            await session.execute(text(statement), params)
        await session.commit()


async def _scalar(sql: str, **params):
    async with db.session_maker() as session:
        return (await session.execute(text(sql), params)).scalar()


async def _calls() -> dict[int, datetime]:
    async with db.session_maker() as session:
        return {row.id: row.created_at for row in await session.execute(select(CallRecord.id, CallRecord.created_at))}


@pytest.fixture
async def five_weeks(monkeypatch):
    """A partitioned `callrecord` with a call every six hours since the Monday five weeks ago (`ref-0`,
    `ref-1`, ...). The three oldest weeks are older than 8 days whatever day it is."""
    if db._engine.dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("head")
        await partitions.ensure([_monday(-offset).date() for offset in range(WEEKS + 1)])
        async with db.session_maker() as session:
            session.add(org := Org(name="drop", slug="drop", created_at=_monday(-WEEKS)))
            await session.flush()
            org_id = org.id
            await session.execute(text("""
                INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind, client,
                                        call_ref, budget_dim, budget_val, created_at, cached, endpoint_id)
                SELECT :org_id, 'member@example.test', 'echo', 'GET', '/', 200, 'call', '', 'ref-' || n, '', '',
                       CAST(:first AS timestamp) + n * interval '6 hours', false, 'a.b'
                FROM generate_series(0, 1000) n WHERE CAST(:first AS timestamp) + n * interval '6 hours' < :now"""),
                {"org_id": org_id, "first": _monday(-WEEKS), "now": utcnow_naive() - timedelta(minutes=5)})
            await session.commit()
        yield org_id
    finally:
        await audit.drain()
        await _drop_everything()
        await db.reset_db()


async def _hide(week: str, state: str) -> None:
    """Leave the week as a run does that stopped inside the detach ("pending") or after it."""
    detach = f"ALTER TABLE callrecord DETACH PARTITION {week} CONCURRENTLY"
    async with partitions.own_connection(lock_timeout="300ms") as connection:
        if state == "detached":
            await connection.execute(text(detach))
            return
        async with db.session_maker() as reader:
            await reader.execute(text("SELECT count(*) FROM callrecord"))
            with pytest.raises(DBAPIError):
                await connection.execute(text(detach))
    assert await _scalar("SELECT bool_or(inhdetachpending) FROM pg_inherits")


@pytest.mark.parametrize("state", ["pending", "detached"])
@pytest.mark.parametrize("erase", ["calls", "team"])
async def test_an_erasure_reaches_a_week_that_is_half_dropped(five_weeks, state, erase):
    await _run("UPDATE callrecord SET path = 'https://a.example.test/secret', error_request = 'secret' "
               "WHERE call_ref = 'ref-3'")
    await _hide(_name(-5), state)
    assert await _scalar("SELECT count(*) FROM callrecord WHERE call_ref = 'ref-3'") == 0
    async with db.session_maker() as session:
        if erase == "calls":
            await evidence_retention.erase_for_calls(session, five_weeks, evidence=["ref-3"], unlink=[], trim=["ref-3"])
        else:
            await cascade_delete_org(await session.get(Org, five_weeks), session)
        await session.commit()
        left = (await session.execute(text(f"SELECT path, error_request FROM {_name(-5)} WHERE call_ref = 'ref-3'"))).all()
    assert left == ([("https://a.example.test", "<erased>")] if erase == "calls" else [])
