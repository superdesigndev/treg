"""0140 drops callrecord's org foreign key, and takes no lock once it is already gone.

The Postgres CI job runs these against a real server.
"""
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from treg.infra import db

migration = import_module("treg.alembic.versions.0140_callrecord_drop_org_fk")


async def _apply(direction):
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            getattr(migration, direction)()

    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def _has_constraint() -> bool:
    async with db._engine.connect() as connection:
        return (await connection.execute(sa.text(
            "SELECT 1 FROM pg_constraint WHERE conname = 'callrecord_org_id_fkey'"))).first() is not None


@pytest.fixture
async def postgres(clients):
    if db._engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL only")
    yield
    if await _has_constraint():
        await _apply("upgrade")


async def test_downgrade_adds_the_constraint_back_and_upgrade_drops_it(postgres):
    await _apply("downgrade")
    assert await _has_constraint()
    await _apply("upgrade")
    assert not await _has_constraint()


async def test_upgrade_takes_no_lock_when_the_constraint_is_already_gone(postgres):
    assert not await _has_constraint()
    async with db._engine.connect() as holder:
        # A writer holding callrecord: an ALTER would wait for it and time out after 1 s.
        await holder.execute(sa.text("LOCK TABLE callrecord IN ROW EXCLUSIVE MODE"))
        await _apply("upgrade")
        await holder.rollback()


@pytest.mark.parametrize("direction, expected", [
    ("upgrade", "IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'callrecord_org_id_fkey'"),
    ("downgrade", "ADD CONSTRAINT callrecord_org_id_fkey FOREIGN KEY(org_id) REFERENCES org (id) NOT VALID"),
])
def test_offline_sql_renders_the_conditional_drop(direction, expected):
    """`alembic upgrade 0139:0140 --sql` has no database to ask: the check is in the SQL."""
    import io

    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql",
                                         opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(migration, direction)()
    sql = buffer.getvalue()
    assert expected in sql, sql
    assert "lock_timeout" not in sql, "the migration session's configured lock_timeout applies"
