"""A pool gives back the connections it no longer needs, so an old process does not hold them
through a rolling deploy."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from treg.infra import db as infra_db


class _Connection:
    def __init__(self) -> None:
        self.closed = False

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def _pool(size: int = 4, overflow: int = 2):
    opened: list[_Connection] = []

    def connect() -> _Connection:
        opened.append(_Connection())
        return opened[-1]

    return infra_db._TrimmedPool(connect, pool_size=size, max_overflow=overflow), opened


def _use(pool, count: int) -> None:
    held = [pool.connect() for _ in range(count)]
    for connection in held:
        connection.close()


def test_an_unused_pool_keeps_one_connection_once_its_peak_is_old():
    pool, _ = _pool()
    _use(pool, 4)
    assert [len(pool.take_idle()) for _ in range(5)] == [0, 0, 0, 3, 0]
    assert (pool.checkedin(), pool.checkedout()) == (1, 0)


def test_a_pool_that_reaches_its_peak_again_closes_nothing():
    pool, opened = _pool()
    for _ in range(10):
        _use(pool, 4)
        assert pool.take_idle() == []
    assert len(opened) == 4


def test_connections_in_use_count_toward_what_is_kept():
    pool, _ = _pool()
    held = [pool.connect() for _ in range(2)]
    _use(pool, 2)
    for _ in range(3):
        assert pool.take_idle() == []
    assert len(pool.take_idle()) == 2
    assert (pool.checkedin(), pool.checkedout()) == (0, 2)
    for connection in held:
        connection.close()
    assert pool.checkedin() == 2


def test_a_connection_returned_while_another_opens_still_counts_toward_the_peak():
    held: list = []

    def connect() -> _Connection:
        if held:
            held.pop().close()   # another request finishes while this one connects
        return _Connection()

    pool = infra_db._TrimmedPool(connect, pool_size=4, max_overflow=2)
    held.append(pool.connect())
    second = pool.connect()
    assert (pool.checkedin(), pool.checkedout()) == (1, 1)
    assert pool.take_idle() == [], "two were needed at once a moment ago"
    second.close()


def test_a_pass_while_connections_are_being_opened_takes_only_idle_ones():
    taken: list[list] = []

    def connect() -> _Connection:
        taken.append(pool.take_idle())
        return _Connection()

    pool = infra_db._TrimmedPool(connect, pool_size=4, max_overflow=2)
    _use(pool, 1)
    held = [pool.connect() for _ in range(3)]
    assert [len(records) for records in taken] == [0, 0, 0]
    pool._peaks.extend([0, 0, 0])   # the peaks have not seen the three yet
    returned = held.pop()
    returned.close()
    assert len(pool.take_idle()) == 1
    assert (pool.checkedin(), pool.checkedout()) == (0, 2)
    for connection in held:
        connection.close()


def test_a_trimmed_pool_can_still_open_its_full_capacity():
    pool, opened = _pool()
    _use(pool, 4)
    for _ in range(4):
        pool.take_idle()
    held = [pool.connect() for _ in range(6)]
    assert pool.checkedout() == 6 and len(opened) == 4 + 5
    for connection in held:
        connection.close()


async def test_the_web_app_trims_its_pools(clients, monkeypatch):
    from treg.bootstrap import create_app
    trimming = asyncio.Event()

    async def trim() -> None:
        trimming.set()
    monkeypatch.setattr(infra_db, "trim_idle_connections", trim)
    app = create_app("control")   # every role shares this lifespan; the others start MCP, once per process
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(trimming.wait(), 1)


async def test_zero_turns_the_trim_off(load_db_module):
    module = load_db_module(database_url="postgresql+asyncpg://app:example@primary.invalid/treg", db_pool_idle_s=0)
    await asyncio.wait_for(module.trim_idle_connections(), 1)


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs asyncpg against PostgreSQL")
async def test_the_server_sees_idle_connections_close_and_the_pool_still_serves(load_db_module):
    module = load_db_module(database_url=infra_db._db_url, db_pool_idle_s=0.3,
                            database_application_name="trimtest")

    async def sessions() -> int:
        async with infra_db._engine.connect() as connection:
            return (await connection.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE 'trimtest%'"))).scalar_one()

    held = [await module._engine.connect() for _ in range(5)]
    for connection in held:
        await connection.execute(text("SELECT 1"))
    for connection in held:
        await connection.close()
    assert await sessions() == 5

    task = asyncio.create_task(module.trim_idle_connections())
    try:
        async with asyncio.timeout(5):
            while await sessions() > 1:
                await asyncio.sleep(0.05)
        async with module._engine.connect() as connection:
            assert (await connection.execute(text("SELECT 1"))).scalar_one() == 1
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
