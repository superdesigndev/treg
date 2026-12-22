"""0166 turns Managed Auth on for every existing team and adds the default providers, keeping any
an operator chose. The Postgres CI job runs it against a real server."""
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import update
from sqlmodel import select

from treg.infra import db
from treg.models import Org

migration = import_module("treg.alembic.versions.0166_managed_auth_on_for_every_team")
DEFAULTS = sorted(migration.DEFAULTS)


@pytest.fixture
async def teams():
    await db.reset_db()
    async with db.session_maker() as session:
        orgs = [Org(name=f"t{i}", slug=f"t{i}") for i in range(5)]
        session.add_all(orgs)
        await session.commit()
        ids = [o.id for o in orgs]
        await session.execute(update(Org).where(Org.id == ids[1]).values(end_user_providers=[]))
        await session.execute(update(Org).where(Org.id == ids[2]).values(
            end_users_enabled=True, end_user_providers=["instagram", "google-search-console"]))
        await session.execute(update(Org).where(Org.id == ids[3]).values(end_users_enabled=False,
                                                                       end_user_providers=["x"]))
        await session.execute(update(Org).where(Org.id == ids[4]).values(
            end_users_enabled=True, end_user_providers=DEFAULTS))
        await session.commit()
    yield ids
    await db.reset_db()


async def _upgrade():
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            migration.upgrade()

    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def _state(ids):
    async with db.session_maker() as session:
        rows = (await session.execute(select(Org).where(Org.id.in_(ids)).order_by(Org.id))).scalars().all()
        return [(o.end_users_enabled, o.end_user_providers) for o in rows]


async def test_every_team_is_on_and_keeps_the_providers_an_operator_chose(teams, monkeypatch):
    monkeypatch.setattr(migration, "BATCH", 2)
    await _upgrade()
    assert await _state(teams) == [
        (True, DEFAULTS),
        (True, DEFAULTS),
        (True, sorted([*DEFAULTS, "instagram"])),
        (True, sorted([*DEFAULTS, "x"])),
        (True, DEFAULTS),
    ]
    await _upgrade()
    assert (await _state(teams))[2] == (True, sorted([*DEFAULTS, "instagram"]))
