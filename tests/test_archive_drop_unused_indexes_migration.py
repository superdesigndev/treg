"""0146 drops the three archive indexes no query uses and leaves the two that are read; refuses a
same-named stranger; downgrade rebuilds them.

The Postgres CI job runs these against a real server.
"""
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from treg.infra import db
from tests.test_alembic_baseline import _drop_everything


migration = import_module("treg.alembic.versions.0146_remove_unused_archive_indexes")
DROPPED = {index for _, _, index in migration.INDEXES}
KEPT = {"ix_archivekey_endpoint_id", "ix_archivesnapshot_refresh_fetched"}


@pytest.fixture
async def created_by_alembic():
    """The head schema plus the three indexes, as a database at 0145 has it."""
    await db.reset_db()
    async with db._engine.begin() as connection:
        for table, column, index in migration.INDEXES:
            await connection.execute(sa.text(f"CREATE INDEX {index} ON {table} ({column})"))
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


async def _definitions() -> dict[str, str]:
    """Name to definition of the indexes this revision drops or must leave alone."""
    async with db._engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            rows = (await connection.execute(sa.text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() "
                "AND tablename IN ('archivekey', 'archivesnapshot')"))).all()
        else:
            rows = (await connection.execute(sa.text(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name IN ('archivekey', 'archivesnapshot')"))).all()
    return {name: definition for name, definition in rows if name in DROPPED | KEPT}


def _ddl(statements: list[str]) -> list[str]:
    return [s for s in statements if s.startswith(("CREATE INDEX", "DROP INDEX"))]


async def test_the_three_are_dropped_the_two_read_ones_stay_and_a_rerun_changes_nothing(
        created_by_alembic):
    before = await _definitions()
    assert set(before) == DROPPED | KEPT
    statements: list[str] = []
    await _apply("upgrade", statements)
    after = await _definitions()
    assert after == {name: before[name] for name in KEPT}
    ddl = _ddl(statements)
    assert len(ddl) == 3
    if db._engine.dialect.name == "postgresql":
        assert all(s.startswith("DROP INDEX CONCURRENTLY IF EXISTS") for s in ddl)

    again: list[str] = []
    await _apply("upgrade", again)
    assert not _ddl(again)
    assert await _definitions() == after


async def test_an_upgrade_that_stopped_part_way_drops_only_what_is_left(created_by_alembic):
    async with db._engine.begin() as connection:
        await connection.execute(sa.text("DROP INDEX ix_archivekey_provider"))
    statements: list[str] = []
    await _apply("upgrade", statements)
    assert len(_ddl(statements)) == 2
    assert set(await _definitions()) == KEPT


async def test_downgrade_rebuilds_them(created_by_alembic):
    before = await _definitions()
    await _apply("upgrade")
    statements: list[str] = []
    await _apply("downgrade", statements)
    assert await _definitions() == before
    ddl = _ddl(statements)
    assert len(ddl) == 3
    if db._engine.dialect.name == "postgresql":
        assert all(s.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS") for s in ddl)

    again: list[str] = []
    await _apply("downgrade", again)
    assert not _ddl(again)


@pytest.mark.parametrize("definition", [
    "CREATE INDEX ix_archivekey_fetched_at ON archivekey (created_at)",
    "CREATE INDEX ix_archivekey_fetched_at ON archivekey (fetched_at, id)",
    "CREATE UNIQUE INDEX ix_archivekey_provider ON archivekey (provider)",
    "CREATE INDEX ix_archivekey_provider ON archivekey (provider) WHERE provider <> ''",
    "CREATE INDEX ix_archivesnapshot_fetched_at ON archivekey (fetched_at)",
])
async def test_a_same_named_index_with_another_definition_is_refused(created_by_alembic, definition):
    name = definition.split(" ON ")[0].split()[-1]
    async with db._engine.begin() as connection:
        await connection.execute(sa.text(f"DROP INDEX {name}"))
        await connection.execute(sa.text(definition))
    before = await _definitions()
    statements: list[str] = []
    with pytest.raises(RuntimeError, match=f"Refusing index migration: {name}"):
        await _apply("upgrade", statements)
    assert not _ddl(statements)
    assert await _definitions() == before
