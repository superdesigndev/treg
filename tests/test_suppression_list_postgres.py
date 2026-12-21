"""The opt-out list reload reads on a connection of its own: it still works while every API pool
slot is taken, also when the API URL is a transaction-pooling PgBouncer, and the server cuts a slow
statement off. Against real PostgreSQL only.

Opt in with TREG_TEST_DB_URL naming a disposable local database.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

import pytest
from sqlalchemy import text

from treg.application.call import suppression as call_suppression
from treg.config import get_settings
from treg.infra import db as infra_db
from treg.infra.db import POOL_SPECS, own_connection_session, reset_db, session_maker

_LOCAL = {"127.0.0.1", "localhost", "::1"}


@pytest.fixture
async def postgres(monkeypatch):
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires a disposable PostgreSQL database (TREG_TEST_DB_URL)")
    assert engine.url.host in _LOCAL, "local databases only"
    await reset_db()
    monkeypatch.setenv("TREG_SUPPRESSION_ENABLED", "true")
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "test-suppression-key")
    get_settings.cache_clear()
    call_suppression.reset()
    yield
    call_suppression.reset()
    get_settings.cache_clear()


async def test_the_list_loads_while_the_api_pool_is_exhausted(postgres):
    spec = POOL_SPECS["api"]
    async with AsyncExitStack() as stack:
        for _ in range(spec["pool_size"] + spec["max_overflow"]):
            conn = await stack.enter_async_context(session_maker.kw["bind"].connect())
            await conn.execute(text("SELECT 1"))
        await call_suppression.warm()
    assert call_suppression._list.loaded and call_suppression.ready()


@pytest.fixture(params=["direct", "pgbouncer"])
async def api_url(request, postgres, monkeypatch):
    if request.param == "pgbouncer":
        if "background" not in infra_db._pooler_urls:
            pytest.skip("requires a PgBouncer via TREG_TEST_POOLER_URL")
        monkeypatch.setitem(session_maker.kw, "bind", infra_db._background_engine)
    return request.param


async def test_the_list_loads_on_either_api_url(api_url):
    await call_suppression.warm()
    assert call_suppression._list.loaded and call_suppression.ready()


async def test_the_own_connection_has_a_statement_timeout(api_url):
    async with own_connection_session(5.0, 0.2) as db:
        assert (await db.execute(text("SHOW statement_timeout"))).scalar_one() == "200ms"
        with pytest.raises(Exception, match="statement timeout|canceling statement"):
            await db.execute(text("SELECT pg_sleep(2)"))


async def test_the_own_connection_names_its_application(api_url, monkeypatch):
    monkeypatch.setenv("TREG_DATABASE_APPLICATION_NAME", "treg-test-reader")
    get_settings.cache_clear()
    async with own_connection_session(5.0, 5.0) as db:
        name = (await db.execute(text("SELECT current_setting('application_name')"))).scalar_one()
    assert name == {"direct": "treg-test-reader:own", "pgbouncer": "treg-test-reader"}[api_url]


async def test_the_own_connection_is_closed_after_use(postgres):
    async with own_connection_session(5.0, 5.0) as db:
        pid = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    await asyncio.sleep(0.05)
    async with session_maker() as db:
        alive = (await db.execute(text("SELECT count(*) FROM pg_stat_activity WHERE pid = :p"),
                                  {"p": pid})).scalar_one()
    assert alive == 0
