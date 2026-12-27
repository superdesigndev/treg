"""`treg-worker db long-queries` reports a statement while it is still running, and a transaction
left open between statements."""

from __future__ import annotations

import asyncio
import json
from argparse import Namespace

import pytest
from sqlalchemy import text

from treg import worker
from treg.infra.db import session_maker


async def _run(capsys, min_seconds: float) -> dict:
    assert await worker._db_long_queries(Namespace(min_seconds=min_seconds)) == 0
    return json.loads(capsys.readouterr().out)


async def test_quiet_database_reports_zero(clients, capsys):
    assert await _run(capsys, 120.0) == {
        "longest_s": 0, "long_queries": [], "oldest_xact_s": 0, "long_transactions": []}


async def _need_postgres() -> None:
    async with session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("pg_stat_activity is PostgreSQL's")


async def test_reports_a_statement_still_running(clients, capsys):
    await _need_postgres()

    async def slow():
        async with session_maker() as db:
            await db.execute(text("SELECT pg_sleep(3)"))

    task = asyncio.create_task(slow())
    await asyncio.sleep(1.5)
    out = await _run(capsys, 1.0)
    await task
    assert out["longest_s"] >= 1
    assert [q["query"] for q in out["long_queries"]] == ["SELECT pg_sleep(3)"]


async def test_reports_a_transaction_idle_between_statements(clients, capsys):
    await _need_postgres()
    async with session_maker() as db:
        await db.execute(text("SELECT 1"))
        await asyncio.sleep(1.5)
        out = await _run(capsys, 1.0)
    assert out["longest_s"] == 0
    assert out["oldest_xact_s"] >= 1
    assert [(t["state"], t["query"]) for t in out["long_transactions"]] == [
        ("idle in transaction", "SELECT 1")]
