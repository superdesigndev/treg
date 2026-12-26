import asyncio

import pytest
from sqlalchemy import text

from treg.infra import db as infra_db

pytestmark = pytest.mark.skipif(not infra_db._is_sqlite, reason="SQLite's file locking only")


async def test_an_open_read_never_holds_up_a_commit():
    async with infra_db._engine.connect() as setup:
        await setup.execute(text("CREATE TABLE IF NOT EXISTS wal_probe (n INTEGER)"))
        await setup.commit()
    try:
        async with infra_db._engine.connect() as reader, infra_db._engine.connect() as writer:
            await reader.exec_driver_sql("BEGIN")
            await reader.execute(text("SELECT count(*) FROM wal_probe"))
            await writer.execute(text("INSERT INTO wal_probe VALUES (1)"))
            await asyncio.wait_for(writer.commit(), 1)
            await reader.rollback()
    finally:
        async with infra_db._engine.connect() as cleanup:
            await cleanup.execute(text("DROP TABLE wal_probe"))
            await cleanup.commit()
