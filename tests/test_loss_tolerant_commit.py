"""Commits that do not wait for the WAL flush (`infra.db.commit_loss_tolerant`).

Only transactions whose every row a primary crash may lose use it: audit, the archive's cache
recordings, demand touches and running totals, and the arena observations. A metered call runs
reserve and settle around those writes; this pins that none of the money or idempotency rows ever
rides a commit that does not wait.
"""

from __future__ import annotations

import ast
import pathlib

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import UpdateBase

from treg import archive, audit
from treg.application import arena_insights
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import ArchiveSnapshot, CallRecord, LedgerEntry
from tests.test_archive_r2 import r2  # noqa: F401 - fixture

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "treg"

# Every table a commit that does not wait may write. A table joins only with a reason in
# data-model.md ("Commits that do not wait for the WAL").
LOSS_TOLERANT_TABLES = {
    "callrecord", "runrecord", "searchlog", "searchmiss", "endpointstatdirty",
    "archivekey", "archivesnapshot", "archiveendpointstat",
    "arenaobservation", "arenaobservationday", "arenainsightstate",
}

# The modules allowed to call the helper.
CALLERS = {"audit.py", "archive.py", "application/arena_insights.py"}

EP = "tikhub.tiktok.video.comments"


def test_only_the_named_loss_tolerant_writers_call_the_helper():
    callers = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        named = any(isinstance(node, ast.Name | ast.Attribute)
                    and getattr(node, "id", getattr(node, "attr", None)) == "commit_loss_tolerant"
                    for node in ast.walk(tree))
        if named:
            callers.add(str(path.relative_to(SRC)))
    assert callers - {"infra/db.py"} == CALLERS


class _Commits(list):
    every: list[set[str]]


@pytest.fixture
def written(monkeypatch):
    """Track the tables each session transaction writes, and every commit through the helper."""
    def note(session, table):
        session.info.setdefault("written", set()).add(table)

    def on_execute(state):
        stmt = state.statement
        if isinstance(stmt, UpdateBase):
            note(state.session, stmt.table.name)
        elif not state.is_select and hasattr(stmt, "text"):
            sql = stmt.text.lstrip().upper()
            if not sql.startswith(("SET ", "SELECT ", "SHOW ")):
                note(state.session, f"text:{sql[:40]}")

    def before_flush(session, _ctx, _instances):
        for obj in (*session.new, *session.dirty, *session.deleted):
            note(session, type(obj).__tablename__)

    every: list[set[str]] = []

    def end(session, transaction):
        if transaction.parent is None and (tables := session.info.pop("written", None)):
            every.append(tables)

    hooks = [("do_orm_execute", on_execute), ("before_flush", before_flush),
             ("after_transaction_end", end)]
    for name, fn in hooks:
        event.listen(Session, name, fn)

    commits = _Commits()
    commits.every = every
    real = infra_db.commit_loss_tolerant

    async def spy(session):
        await session.flush()
        commits.append(set(session.sync_session.info.get("written", ())))
        await real(session)

    for module in (infra_db, audit, arena_insights):
        monkeypatch.setattr(module, "commit_loss_tolerant", spy)
    yield commits
    for name, fn in hooks:
        event.remove(Session, name, fn)


@pytest.fixture
def shadow(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATFORM-TIKHUB-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
    yield
    get_settings.cache_clear()


async def test_a_metered_call_commits_money_durably_and_only_its_records_without_waiting(
        clients, shadow, written):
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.status_code == 200, r.text
    await audit.drain()
    await archive.drain()

    async with session_maker() as s:
        assert (await s.execute(select(LedgerEntry))).scalars().first() is not None
        assert (await s.execute(select(CallRecord))).scalars().first() is not None
        assert (await s.execute(select(ArchiveSnapshot))).scalars().first() is not None
    assert written, "no write went through the helper"
    assert all(tables <= LOSS_TOLERANT_TABLES for tables in written), written
    # The tracking sees money writes too: they happened, just never through the helper.
    assert any("ledgerentry" in tables for tables in written.every), written.every
    seen = set().union(*written)
    assert {"callrecord", "archivekey", "archivesnapshot", "archiveendpointstat"} <= seen


@pytest.mark.parametrize("origin", ["async_terminal"])
async def test_a_recording_that_is_not_a_callers_answer_commits_durably(clients, written, origin):
    await archive._store(
        method="GET", endpoint_id=EP, provider="tikhub", url="treg://asynctasks/call-1",
        caller_body=b"", headers={}, status_code=200, media_type="application/json",
        body=b'{"done": true}', origin=origin)
    async with session_maker() as s:
        snapshot = (await s.execute(select(ArchiveSnapshot))).scalars().one()
    assert snapshot.origin == origin
    assert not any("archivesnapshot" in tables for tables in written)


async def test_arena_observations_commit_without_waiting(clients, written):
    await arena_insights.collect_batch(session_maker)
    assert written and all(tables <= LOSS_TOLERANT_TABLES for tables in written)


@pytest.mark.skipif(infra_db._is_sqlite, reason="synchronous_commit is a PostgreSQL setting")
async def test_the_setting_covers_one_transaction_only(clients):
    async with session_maker() as s:
        await s.execute(text("SELECT 1"))
        await s.execute(infra_db._NO_WAL_FLUSH_WAIT)
        assert (await s.execute(text("SHOW synchronous_commit"))).scalar_one() == "off"
        await infra_db.commit_loss_tolerant(s)
        assert (await s.execute(text("SHOW synchronous_commit"))).scalar_one() == "on"


async def test_a_private_body_in_object_storage_commits_durably(clients, r2, written, monkeypatch):
    """Team erasure finds an uploaded private body only through its snapshot row."""
    from tests.test_archive import OWN, _own_key, _vendor_says

    _vendor_says(monkeypatch, OWN)
    monkeypatch.delitem(catalog_store.load().by_id[EP], "cache")
    await _own_key(clients)
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200
    await archive.drain()
    async with session_maker() as s:
        snapshot = (await s.execute(select(ArchiveSnapshot))).scalars().one()
    assert snapshot.body_storage in ("r2", "both")
    assert not any("archivesnapshot" in tables for tables in written)
