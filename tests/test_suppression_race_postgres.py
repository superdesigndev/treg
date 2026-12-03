"""Adds to the people opt-out list under two keys at once: the add that read the list as its own
finishes before the other reads it, so no entry is left under a key the key-check row does not
vouch for. Against real PostgreSQL only: the guarantee rests on its advisory lock.

Opt in with TREG_TEST_DB_URL naming a disposable local database.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text

from treg.application import suppression as listing
from treg.config import get_settings
from treg.domain import suppression as rules
from treg.infra.db import reset_db, session_maker
from treg.models import PeopleSuppression

_LOCAL = {"127.0.0.1", "localhost", "::1"}
OLD, NEW = "the-old-key", "the-new-key"


@pytest.fixture
async def postgres():
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires a disposable PostgreSQL database (TREG_TEST_DB_URL)")
    assert engine.url.host in _LOCAL, "local databases only"
    await reset_db()
    yield
    get_settings.cache_clear()


def _use_key(monkeypatch, key: str) -> None:
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", key)
    get_settings.cache_clear()


async def _waiting_on_an_advisory_lock() -> None:
    async with session_maker() as db:
        for _ in range(200):
            if (await db.execute(text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event = 'advisory'"))).scalar_one():
                return
            await db.rollback()  # PostgreSQL keeps one pg_stat_activity snapshot per transaction
            await asyncio.sleep(0.02)
    raise AssertionError("the new-key add never waited on the list's add lock")


async def test_an_add_with_a_new_key_waits_for_an_old_key_add_that_read_ok(postgres, monkeypatch):
    _use_key(monkeypatch, OLD)
    first = await listing.add("email", "first@acme.com", note="", added_by="test")
    await listing.remove(first["id"])  # an empty list whose key-check row is the old key's

    real = listing._key_state
    read_ok, resume = asyncio.Event(), asyncio.Event()

    async def key_state(db, k):
        found = await real(db, k)
        if k == OLD.encode():
            assert found[0] == "ok"
            read_ok.set()
            await resume.wait()  # read `ok` on an empty list; not inserted yet
        return found

    monkeypatch.setattr(listing, "_key_state", key_state)
    old_add = asyncio.create_task(listing.add("email", "jane@acme.com", note="", added_by="old"))
    await read_ok.wait()
    _use_key(monkeypatch, NEW)
    new_add = asyncio.create_task(listing.add("email", "john@acme.com", note="", added_by="new"))
    try:
        await _waiting_on_an_advisory_lock()
        assert not new_add.done()
    finally:
        resume.set()
    assert (await old_add)["created"] is True
    with pytest.raises(listing.SuppressionError) as refused:
        await new_add
    assert refused.value.kind == "key_mismatch"

    async with session_maker() as db:
        rows = (await db.execute(select(PeopleSuppression))).scalars().all()
    check = [r for r in rows if r.kind == rules.KEYCHECK_KIND]
    assert [r.extra_digests for r in check] == [rules.keycheck_digest(OLD.encode())]
    assert [r.added_by for r in rows if r.kind != rules.KEYCHECK_KIND] == ["old"]
