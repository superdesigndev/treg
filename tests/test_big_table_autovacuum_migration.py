"""0150 sets the large tables' autovacuum parameters and downgrade resets the ones it added.

The Postgres CI job runs these against a real server.
"""
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from treg.infra import db


migration = import_module("treg.alembic.versions.0150_big_table_autovacuum")
# Stated here, not read from the revision, so a wrong value in the revision fails the test.
_THROTTLE = {"autovacuum_vacuum_cost_delay": "10", "autovacuum_vacuum_cost_limit": "200"}
_APPEND = {
    "autovacuum_vacuum_insert_scale_factor": "0",
    "autovacuum_vacuum_insert_threshold": "5000000",
    "autovacuum_analyze_scale_factor": "0.02",
}
_UPDATED = {
    "autovacuum_vacuum_scale_factor": "0.02",
    "autovacuum_vacuum_insert_scale_factor": "0",
    "autovacuum_vacuum_insert_threshold": "10000000",
    "autovacuum_analyze_scale_factor": "0.02",
}
_IDEMPOTENTCALL = ({"autovacuum_vacuum_scale_factor": "0.02"},
                   {"autovacuum_vacuum_scale_factor": "0.02"})
# Per table: its own options, then its TOAST table's.
EXPECTED = {
    "ledgerentry": ({**_APPEND, "autovacuum_freeze_min_age": "0", **_THROTTLE}, {}),
    "callrecord": ({**_APPEND, "autovacuum_freeze_min_age": "0", **_THROTTLE}, {}),
    "archivesnapshot": ({**_APPEND, **_THROTTLE}, {}),
    "archivekey": ({**_UPDATED, **_THROTTLE},
                   {"autovacuum_vacuum_scale_factor": "0.02", **_THROTTLE}),
    "archivekeyorg": ({**_UPDATED, **_THROTTLE}, {}),
    "idempotentcall": _IDEMPOTENTCALL,
}
AFTER_DOWNGRADE = {**{table: ({}, {}) for table in EXPECTED}, "idempotentcall": _IDEMPOTENTCALL}


async def _apply(direction) -> list[str]:
    """The ALTER statements the run sent."""
    statements: list[str] = []

    def run(connection):
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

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
    return [statement for statement in statements if statement.startswith("ALTER")]


async def _options() -> dict[str, tuple[dict[str, str], dict[str, str]]]:
    found = {}
    async with db._engine.connect() as connection:
        for table in EXPECTED:
            row = (await connection.execute(sa.text(
                "SELECT c.reloptions, t.reloptions FROM pg_class c "
                "LEFT JOIN pg_class t ON t.oid = c.reltoastrelid "
                "WHERE c.oid = CAST(:name AS regclass)"), {"name": table})).one()
            found[table] = tuple(dict(option.split("=", 1) for option in options or [])
                                 for options in row)
    return found


async def test_the_parameters_are_set_and_reset(clients):
    if db._engine.dialect.name != "postgresql":
        pytest.skip("SQLite has no autovacuum; the revision only records itself there")
    await _apply("downgrade")
    await _apply("upgrade")
    assert await _options() == EXPECTED
    assert await _apply("upgrade") == []     # every value is in place: no statement, no lock
    assert await _options() == EXPECTED
    await _apply("downgrade")
    assert await _options() == AFTER_DOWNGRADE
    # idempotentcall already holds its values, as on a database where an operator set them.
    altered = await _apply("upgrade")
    assert len(altered) == len(EXPECTED) - 1
    assert not any("idempotentcall" in statement for statement in altered)
    assert await _options() == EXPECTED


async def test_a_table_missing_one_value_is_set_again(clients):
    if db._engine.dialect.name != "postgresql":
        pytest.skip("SQLite has no autovacuum; the revision only records itself there")
    await _apply("upgrade")
    async with db._engine.connect() as connection:
        await connection.execute(sa.text(
            "ALTER TABLE archivekey SET (toast.autovacuum_vacuum_cost_limit = 400)"))
        await connection.execute(sa.text(
            "ALTER TABLE ledgerentry RESET (autovacuum_freeze_min_age)"))
        await connection.commit()
    altered = await _apply("upgrade")
    assert sorted(statement.split()[2] for statement in altered) == ["archivekey", "ledgerentry"]
    assert await _options() == EXPECTED


async def test_sqlite_records_the_revision_only(clients):
    if db._engine.dialect.name == "postgresql":
        pytest.skip("PostgreSQL sets the parameters")
    assert await _apply("upgrade") == []
    assert await _apply("downgrade") == []


def test_a_server_before_postgresql_13_is_not_given_the_insert_parameters():
    def as_statement_options(expected):
        return {table: {**own, **{"toast." + name: value for name, value in toast.items()}}
                for table, (own, toast) in expected.items()}

    assert migration.settings_for(160004) == as_statement_options(EXPECTED)
    older = migration.settings_for(120020)
    assert older["ledgerentry"] == {
        "autovacuum_analyze_scale_factor": "0.02", "autovacuum_freeze_min_age": "0", **_THROTTLE}
    assert not any("insert" in name for settings in older.values() for name in settings)
