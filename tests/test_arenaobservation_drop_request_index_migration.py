"""0147 drops the index on `arenaobservation` no query uses; refuses a same-named stranger; downgrade
rebuilds it. The Postgres CI job runs these against a real server.
"""
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from treg.infra import db
from tests.test_alembic_baseline import _drop_everything


migration = import_module("treg.alembic.versions.0147_arenaobservation_drop_request_index")
TABLE = "arenaobservation"
NAMES = {name for name, _ in migration.INDEXES}


async def _create_old():
    async with db._engine.begin() as connection:
        for name, columns in migration.INDEXES:
            await connection.execute(sa.text(f"CREATE INDEX {name} ON {TABLE} ({', '.join(columns)})"))


@pytest.fixture
async def before():
    """The head schema plus the dropped index, as a database at 0146 has it."""
    await db.reset_db()
    await _create_old()
    try:
        yield
    finally:
        await _drop_everything()
        await db.reset_db()


async def _apply(direction, statements=None):
    def run(connection):
        def record(conn, cursor, statement, *args):
            if statements is not None:
                statements.append(statement.strip())
        sa.event.listen(connection, "before_cursor_execute", record)
        try:
            context = MigrationContext.configure(connection)
            with context.begin_transaction(), Operations.context(context):
                getattr(migration, direction)()
        finally:
            sa.event.remove(connection, "before_cursor_execute", record)

    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def _indexes() -> set[str]:
    async with db._engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            rows = (await connection.execute(sa.text(
                f"SELECT indexname FROM pg_indexes WHERE tablename = '{TABLE}'"))).scalars().all()
        else:
            rows = (await connection.execute(sa.text(
                f"SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = '{TABLE}'"
            ))).scalars().all()
    return set(rows)


def _ddl(statements: list[str]) -> list[str]:
    return [s for s in statements if s.startswith(("CREATE INDEX", "DROP INDEX"))]


async def test_the_head_schema_does_not_declare_them():
    await db.reset_db()
    try:
        assert not NAMES & await _indexes()
    finally:
        await _drop_everything()
        await db.reset_db()


async def test_upgrade_drops_them_and_a_rerun_changes_nothing(before):
    others = await _indexes() - NAMES
    assert NAMES <= await _indexes()
    statements: list[str] = []
    await _apply("upgrade", statements)
    assert await _indexes() == others
    ddl = _ddl(statements)
    assert len(ddl) == len(NAMES)
    if db._engine.dialect.name == "postgresql":
        assert all(s.startswith("DROP INDEX CONCURRENTLY IF EXISTS") for s in ddl)

    again: list[str] = []
    await _apply("upgrade", again)
    assert not _ddl(again)


async def test_downgrade_rebuilds_them(before):
    await _apply("upgrade")
    statements: list[str] = []
    await _apply("downgrade", statements)
    assert NAMES <= await _indexes()
    if db._engine.dialect.name == "postgresql":
        assert all(s.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS") for s in _ddl(statements))


async def test_a_same_named_index_with_another_definition_is_refused():
    name, columns = migration.INDEXES[0]
    await db.reset_db()
    try:
        async with db._engine.begin() as connection:
            await connection.execute(sa.text(
                f"CREATE UNIQUE INDEX {name} ON {TABLE} ({', '.join(columns)}, id)"))
        statements: list[str] = []
        with pytest.raises(RuntimeError, match="Refusing index migration"):
            await _apply("upgrade", statements)
        assert not _ddl(statements)
        assert name in await _indexes()
    finally:
        await _drop_everything()
        await db.reset_db()
