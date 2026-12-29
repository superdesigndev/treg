"""0174 drops the arena observation tables and keeps the publication. The downgrade must send the
old collector back to the start, or it publishes empty results over it. The Postgres CI job runs
this against a real server."""
from datetime import datetime
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from treg.infra import db
from treg.models import ArenaInsightState
from tests.test_alembic_baseline import _drop_everything

migration = import_module("treg.alembic.versions.0174_drop_arena_observations")
TABLES = {"arenaobservation", "arenaobservationday"}


@pytest.fixture
async def head_schema():
    await db.reset_db()
    try:
        yield
    finally:
        await _drop_everything()
        await db.reset_db()


async def _apply(direction):
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            getattr(migration, direction)()

    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def _tables():
    async with db._engine.connect() as connection:
        return TABLES & set(await connection.run_sync(lambda c: sa.inspect(c).get_table_names()))


async def test_the_publication_survives_both_ways_and_a_downgraded_collector_starts_over(head_schema):
    at = datetime(2026, 1, 2)
    async with db.session_maker() as s:
        s.add(ArenaInsightState(id="v", cursor=9, resume_cursor=9, scan_until=at, updated_at=at,
                                rolled_until=at, payload={"rows": [1]}))
        await s.commit()
    await _apply("downgrade")
    assert await _tables() == TABLES
    await _apply("upgrade")
    assert await _tables() == set()
    async with db.session_maker() as s:
        state = await s.get(ArenaInsightState, "v")
    assert state.payload == {"rows": [1]}
    assert (state.cursor, state.resume_cursor, state.updated_at, state.rolled_until) == (
        0, 0, datetime(2000, 1, 1), None)
