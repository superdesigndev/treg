"""The tag spend rollup against real concurrent PostgreSQL transactions: a settle still open past
its day's end keeps the day out of the rollup, so the cap never reads low; the rollup and a team's
deletion take their locks in one order whichever comes first; the rollup's lock on a team never
holds up a balance update; and a settle's stamp is never earlier than its transaction's start.

Opt in with TREG_TEST_DB_URL naming a disposable local database.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text, update

from treg.application import tag_spend_rollup as rollup
from treg.domain import money
from treg.domain.governance import teams
from treg.domain.money import tag_rollup
from treg.infra.db import reset_db, session_maker
from treg.models import Org, TagSpend, TagSpendDay

_LOCAL = {"127.0.0.1", "localhost", "::1"}
MONTH = datetime(2026, 10, 1)


@pytest.fixture
async def postgres():
    engine = session_maker.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires a disposable PostgreSQL database (TREG_TEST_DB_URL)")
    assert engine.url.host in _LOCAL, "local databases only"
    await reset_db()


async def _team() -> int:
    async with session_maker() as db:
        org = Org(name="rollup", slug=f"rollup-{uuid4().hex}", balance_micro=1_000_000)
        db.add(org)
        await db.commit()
        return org.id


def _row(org_id: int, at: datetime, amount: int) -> TagSpend:
    return TagSpend(org_id=org_id, dim="customer", val="c1", hold_id=uuid4().hex,
                    amount_micro=amount, settled=True, created_at=at)


async def _spent(org_id: int) -> int:
    async with session_maker() as db:
        return await money.tag_spent_since(db, org_id, "customer", "c1", MONTH)


async def _committed(org_id: int) -> int:
    async with session_maker() as db:
        return int((await db.execute(select(func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
            TagSpend.org_id == org_id, TagSpend.created_at >= MONTH))).scalar_one())


async def _rollup_rows(org_id: int) -> int:
    async with session_maker() as db:
        return (await db.execute(select(func.count()).select_from(TagSpendDay)
                                 .where(TagSpendDay.org_id == org_id))).scalar_one()


async def _pid(db) -> int:
    return (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _waiting_on_a_lock(pid: int) -> None:
    async with session_maker() as db:
        for _ in range(250):
            if (await db.execute(text(
                    "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid})).scalar():
                return
            await db.commit()
            await asyncio.sleep(0.02)
    raise AssertionError(f"backend {pid} never waited on a lock")


async def test_a_settle_still_open_past_midnight_keeps_its_day_out_and_the_cap_never_low(postgres):
    org_id = await _team()
    async with session_maker() as db:
        db.add(_row(org_id, MONTH + timedelta(hours=3), 10))
        await db.commit()
    # A settle that stamped its row a moment before the 1st ended and has not committed yet.
    late = session_maker()
    late.add(_row(org_id, MONTH + timedelta(hours=23, minutes=59, seconds=59), 5))
    await late.flush()

    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2), wait_s=0.2)
    assert got["waiting"] == 1 and got["rolled"] == []
    assert await _spent(org_id) == await _committed(org_id) == 10

    await late.commit()
    await late.close()
    assert await _spent(org_id) == await _committed(org_id) == 15
    got = await rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2), wait_s=0.2)
    assert got["waiting"] == 0 and got["rolled"] == ["2026-10-01"]
    async with session_maker() as db:
        assert await tag_rollup.day_rows(db, "2026-10-01") == {(org_id, "customer", "c1"): (15, 2)}
    assert await _spent(org_id) == await _committed(org_id) == 15


async def _rolled_team() -> int:
    org_id = await _team()
    async with session_maker() as db:
        await tag_rollup.replace_day(db, "2026-10-01", {(org_id, "customer", "c1"): (10, 1)})
        await db.commit()
    return org_id


async def _a_backend_waits_on_a_lock(*, besides: int) -> None:
    async with session_maker() as db:
        for _ in range(250):
            if (await db.execute(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND pid <> :pid"), {"pid": besides})).scalar():
                return
            await db.commit()
            await asyncio.sleep(0.02)
    raise AssertionError("the recheck never waited on the deletion's lock")


async def test_a_recheck_meeting_a_deletion_that_took_the_rollup_rows_first_does_not_deadlock(postgres):
    org_id = await _rolled_team()
    async with session_maker() as db:
        db.add(_row(org_id, MONTH + timedelta(hours=3), 15))  # differs from the rolled 10: replaced
        state = await tag_rollup.cursor(db, first_day="2026-10-01")
        state.next_day = "2026-10-02"
        db.add(state)
        await db.commit()
    deletion = session_maker()
    # The deletion's walk has deleted the team's rollup rows; the team row is still there.
    await deletion.execute(TagSpendDay.__table__.delete().where(TagSpendDay.org_id == org_id))
    pid = await _pid(deletion)
    recheck = asyncio.create_task(rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2)))
    await _a_backend_waits_on_a_lock(besides=pid)
    await deletion.execute(text("SET LOCAL lock_timeout = '5s'"))
    await deletion.execute(Org.__table__.delete().where(Org.id == org_id))
    await deletion.commit()
    await deletion.close()
    got = await asyncio.wait_for(recheck, 10)
    assert got["rechecked"][0]["recounted"] == (15, 1)
    assert await _rollup_rows(org_id) == 0


async def test_a_deletion_after_the_rollup_wrote_waits_for_it_and_leaves_no_row(postgres):
    org_id = await _rolled_team()
    writer = session_maker()
    await tag_rollup.replace_day(writer, "2026-10-01", {(org_id, "customer", "c1"): (20, 2)})

    # Its lock on the team row is FOR KEY SHARE: a balance update goes straight through.
    async with session_maker() as db:
        await db.execute(text("SET LOCAL lock_timeout = '1s'"))
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=Org.balance_micro - 1))
        await db.commit()

    async def delete_team() -> None:
        async with session_maker() as db:
            pid.set_result(await _pid(db))
            await teams.cascade_delete_org(await db.get(Org, org_id), db)
            await db.commit()

    pid: asyncio.Future = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(delete_team())
    await _waiting_on_a_lock(await pid)
    await writer.commit()
    await writer.close()
    await asyncio.wait_for(task, 10)
    async with session_maker() as db:
        assert await db.get(Org, org_id) is None
    assert await _rollup_rows(org_id) == 0


async def test_a_settle_stamps_its_tag_rows_after_its_transaction_began(postgres, monkeypatch):
    """The rule the open-transaction wait rests on, checked by order rather than by reading two
    clocks: the stamp comes from the app host's clock and the transaction's start from the
    database's, and those drift apart (a host clock stepped back 90 ms trails the server), which is
    what `rollup.SKEW` allows for."""
    org_id = await _team()
    async with session_maker() as db:
        await money.grant(db, org_id, amount_micro=1_000_000)
        await db.commit()
        call_id = await money.reserve(db, org_id, "test.rollup", 1_000, tags={"customer": "c1"})
    seen: list[tuple[str, datetime | None]] = []
    host_now = money._now

    def stamped() -> datetime:
        seen.append(("now", at := host_now()))
        return at

    def statement_ran(*_) -> None:
        seen.append(("sql", None))

    monkeypatch.setattr(money, "_now", stamped)
    engine = session_maker.kw["bind"].sync_engine
    event.listen(engine, "after_cursor_execute", statement_ran)
    try:
        async with session_maker() as db:
            await money.settle_in_transaction(db, call_id, 1_000)
            await db.flush()
            began = (await db.execute(text(
                "SELECT (xact_start AT TIME ZONE 'UTC') FROM pg_stat_activity "
                "WHERE pid = pg_backend_pid()"))).scalar_one()
            stamp = (await db.execute(select(TagSpend.created_at).where(TagSpend.hold_id == call_id))).scalar_one()
            await db.commit()
    finally:
        event.remove(engine, "after_cursor_execute", statement_ran)
    first_statement = seen.index(("sql", None))
    assert ("now", stamp) in seen[first_statement:], "stamped before the transaction's first statement"
    assert stamp >= began - rollup.SKEW


async def test_a_transaction_the_rollups_role_cannot_see_counts_as_open(postgres):
    """PostgreSQL hides another role's session from a role without pg_read_all_stats; nothing then
    shows that its transaction ended, so the wait must not read it as closed."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    url = session_maker.kw["bind"].url
    suffix = uuid4().hex[:8]
    roles = (f"treg_fence_watcher_{suffix}", f"treg_fence_writer_{suffix}")
    async with session_maker() as db:
        for role in roles:
            await db.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'fence'"))
            await db.execute(text(f'GRANT CONNECT ON DATABASE "{url.database}" TO {role}'))
        await db.commit()
    watcher, writer = (create_async_engine(url.set(username=role, password="fence")) for role in roles)
    try:
        async with writer.connect() as conn:
            await conn.execute(text("SELECT 1"))  # a transaction open since before the run
            factory = async_sessionmaker(watcher, expire_on_commit=False)
            t0 = await rollup.database_now(factory)
            assert await rollup.open_writers(factory, t0, wait_s=0) >= 1
            await conn.rollback()
    finally:
        await watcher.dispose()
        await writer.dispose()
        async with session_maker() as db:
            for role in roles:
                await db.execute(text(f'REVOKE CONNECT ON DATABASE "{url.database}" FROM {role}'))
                await db.execute(text(f"DROP ROLE {role}"))
            await db.commit()


async def test_a_session_that_hides_its_activity_counts_as_open(postgres):
    """With `track_activities` off, an open transaction shows no start."""
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(session_maker.kw["bind"].url,
                                 connect_args={"server_settings": {"track_activities": "off"}})
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            t0 = await rollup.database_now(session_maker)
            assert await rollup.open_writers(session_maker, t0, wait_s=0) == 1
            await conn.rollback()
    finally:
        await engine.dispose()


async def test_the_cap_read_finds_open_holds_by_hold_id_not_by_the_tags_rolled_days(postgres):
    """Each open hold of the team is one lookup of its own rows by `hold_id`. On a large table the
    statistics undercount distinct `hold_id`s and overcount how selective one tag's rolled days are,
    so with `org_id` or the date range in that lookup's WHERE the planner scanned the tag's rolled
    days, or every team's rows of those days, once per hold (the team's allowance hold included):
    a busy tag's month times the team's open holds, on every capped call. The statistics below make
    those plans the cheaper-looking ones; they are set inside a transaction that is rolled back."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession

    from treg.models import Hold

    org_id = await _team()
    held_at = MONTH + timedelta(hours=12)
    async with session_maker() as db:
        db.add_all([_row(org_id, MONTH + timedelta(minutes=m), 1) for m in range(0, 1440, 3)])
        db.add_all([Hold(id=f"open-{i}", org_id=org_id, amount_micro=1, created_at=held_at)
                    for i in range(20)])
        db.add_all([TagSpend(org_id=org_id, dim="customer", val="c1", hold_id=f"open-{i}",
                             amount_micro=3, settled=False, created_at=held_at) for i in range(20)])
        # Other teams and values, so the planner's estimate for one tag's rows is as small as
        # production's.
        await db.execute(text(
            "INSERT INTO tagspend (org_id, dim, val, hold_id, amount_micro, settled, created_at) "
            "SELECT -1 - g % 500, 'customer', 'v' || g % 97, md5(g::text), 1, true, "
            "CAST(:month AS timestamp) + g * interval '9 second' FROM generate_series(1, 100000) g"),
            {"month": MONTH})
        await db.commit()
    await rollup.refresh(session_maker, now=MONTH + timedelta(days=1, hours=2), wait_s=0)
    seen: list[tuple[str, tuple]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "tagspendday" in statement:
            seen.append((statement, parameters))

    engine = session_maker.kw["bind"]
    async with engine.connect() as conn:
        trans = await conn.begin()
        try:
            await conn.execute(text("ALTER TABLE tagspend ALTER hold_id SET (n_distinct = 300)"))
            await conn.execute(text("ANALYZE tagspend"))
            event.listen(engine.sync_engine, "before_cursor_execute", capture)
            try:
                db = AsyncSession(bind=conn)
                spent = await money.tag_spent_since(db, org_id, "customer", "c1", MONTH)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", capture)
            statement, parameters = seen[-1]
            plan = "\n".join(row[0] for row in (await conn.exec_driver_sql(
                "EXPLAIN " + statement, parameters)).all())
        finally:
            await trans.rollback()
    assert spent == 480 + 20 * 3
    start = plan.index("SubPlan")
    end = plan.find("InitPlan", start)
    per_hold = plan[start:end if end != -1 else None]
    assert "ix_tagspend_hold_id" in per_hold, plan
    assert "ix_tagspend_org_dim_val_created" not in per_hold, plan
    assert "ix_tagspend_created_at" not in per_hold, plan
    assert "BitmapAnd" not in per_hold, plan
