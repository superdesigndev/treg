"""0142 moves every stored 5 charges per hour (the old pre-filled default) to 0, no hourly limit."""
import asyncio

import pytest
import sqlalchemy as sa
from alembic import command

from tests.test_alembic_baseline import _drop_everything, _upgrade_to
from treg import audit
from treg.infra import db
from treg.maintenance import _alembic_config
from treg.models import Org


@pytest.fixture
async def at_0141():
    await audit.drain()
    await _drop_everything()
    try:
        await _upgrade_to("0141")
        yield
    finally:
        await _drop_everything()
        await db.reset_db()


async def test_a_stored_five_becomes_no_hourly_limit_and_a_chosen_number_stays(at_0141):
    chosen = {0: 0, 1: 1, 2: 2, 5: 0, 10: 10, 60: 60}
    stored = [list(chosen)[i % len(chosen)] for i in range(450)]   # more than one batch of fives
    async with db.session_maker() as s:
        s.add_all(Org(name=f"t{i}", slug=f"t{i}", autotopup_max_per_hour=n) for i, n in enumerate(stored))
        await s.commit()
    await db._engine.dispose()
    await asyncio.to_thread(command.upgrade, _alembic_config(), "0142")
    async with db._engine.begin() as connection:
        rows = (await connection.execute(sa.text(
            "SELECT slug, autotopup_max_per_hour FROM org"))).all()
    assert len(rows) == len(stored)
    assert all(n == chosen[stored[int(slug[1:])]] for slug, n in rows)
