"""Race a real wall replacement against team deletion in both lock orders."""

import asyncio

import pytest
from sqlalchemy import select, text

from treg.application import wrapped
from treg.domain.governance import teams
from treg.domain.identity.session import make_session
from treg.infra.db import session_maker
from treg.models import Membership, Org, WrappedShare


async def _wait_for_waiter(db):
    blocked = text(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    )
    while not await db.scalar(blocked):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("publish_first", [True, False], ids=["publish", "delete"])
async def test_wall_replacement_and_team_deletion(clients, monkeypatch, publish_first):
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    assert engine.url.host in {"127.0.0.1", "localhost", "::1"}
    async with session_maker() as db:
        owner = (
            await db.execute(select(Membership).where(Membership.role == "owner"))
        ).scalar_one()
        org_id = owner.org_id
        cookie = make_session(owner.user_id)

    async def publish():
        async with session_maker() as db:
            return await wrapped.create_share(
                db,
                cookie,
                org_id,
                scope="team",
                hide_spend=True,
                anonymous=True,
                show_on_wall=True,
                hide_top_endpoints=True,
            )

    await publish()
    locked = asyncio.Event()
    lock_team = wrapped._lock_share_team

    async def pause_before_replacement(db, org):
        await lock_team(db, org)
        locked.set()
        await _wait_for_waiter(db)

    async def delete():
        async with session_maker() as db:
            await teams.cascade_delete_org(await db.get(Org, org_id), db)
            if not publish_first:
                locked.set()
                await _wait_for_waiter(db)
            await db.commit()

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        if publish_first:
            monkeypatch.setattr(wrapped, "_lock_share_team", pause_before_replacement)
            tasks.create_task(publish())
            await locked.wait()
            tasks.create_task(delete())
        else:
            tasks.create_task(delete())
            await locked.wait()
            with pytest.raises(wrapped.ShareError, match="team unavailable") as exc:
                await publish()
            assert exc.value.status == 403

    async with session_maker() as db:
        assert await db.get(Org, org_id) is None
        assert (
            await db.scalar(
                select(WrappedShare.token).where(WrappedShare.org_id == org_id)
            )
            is None
        )
