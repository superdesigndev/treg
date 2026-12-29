"""The call usage rollup behind the Usage page's counts and the observed-agents roster:
`treg-worker usage rollup`.

What these pin: that the reports read from the rollup answer exactly what the live audit-table
aggregate answered (the rows after the cursor included, nothing counted twice); that a re-run or a
capped backfill never folds a row twice; that a row inside the lag waits; that the reports say the
history is being prepared until the first backfill catches up, and name where it begins.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from treg.application import call_usage, call_usage_rollup as rollup
from treg.domain.governance.teams import cascade_delete_org
from treg.infra import team_guard
from treg.routers import orgs
from treg.infra.db import _engine as engine, session_maker
from treg.models import CallRecord, CallUsageCursor, CallUsageDay, Membership, Org, RunRecord, User
from treg.timeutil import utcnow_naive


def _call(org_id: int, email: str, tool: str, at, *, kind: str = "call", client: str = "claude-code") -> CallRecord:
    return CallRecord(org_id=org_id, user_email=email, tool_name=tool, method="GET", path="/",
                      status_code=200, kind=kind, client=client, created_at=at)


async def _add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


async def _in_history() -> int:
    start = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0) \
        - timedelta(days=rollup.HISTORY_DAYS - 1)
    async with session_maker() as db:
        return int((await db.execute(select(func.count()).select_from(CallRecord).where(
            CallRecord.org_id.is_not(None), CallRecord.created_at >= start))).scalar_one())


async def _folded(org_id: int | None = None) -> int:
    async with session_maker() as db:
        q = select(func.coalesce(func.sum(CallUsageDay.calls), 0))
        if org_id is not None:
            q = q.where(CallUsageDay.org_id == org_id)
        return int((await db.execute(q)).scalar_one())


async def _team(clients) -> tuple[int, int]:
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    async with session_maker() as db:
        other = Org(name="Other", slug="other-usage-rollup")
        db.add(other)
        await db.commit()
        return org_id, other.id


async def _seed(org_id: int, other_id: int) -> None:
    now = utcnow_naive()
    await _add(
        _call(org_id, "a@example.dev", "exa.search", now - timedelta(minutes=5)),
        _call(org_id, "a@example.dev", "exa.search", now - timedelta(days=1)),
        _call(org_id, "a@example.dev", "gh", now - timedelta(minutes=5), kind="local_run", client="cli"),
        _call(org_id, "b@example.dev", "tavily.search", now - timedelta(days=3), client="cursor"),
        _call(org_id, "b@example.dev", "exa.search", now - timedelta(minutes=5), kind="odd", client=""),
        _call(org_id, "a@example.dev", "exa.search", now - timedelta(days=40)),   # before the history
        _call(other_id, "a@example.dev", "exa.search", now - timedelta(minutes=5)),
        RunRecord(org_id=org_id, user_email="b@example.dev", bundle_name="gh", argv=["x"], exit_code=0,
                  duration_ms=5, client="cursor", created_at=now - timedelta(days=1)),
    )


async def _reports(clients, org_id: int) -> tuple[dict, list]:
    usage = (await clients.get(f"/orgs/{org_id}/usage?days=30")).json()
    observed = (await clients.get(f"/orgs/{org_id}/agents/observed")).json()
    usage.pop("history_from", None)
    return usage, observed


async def test_reports_from_the_rollup_equal_the_live_aggregate(clients):
    org_id, other_id = await _team(clients)
    await _seed(org_id, other_id)
    live_usage, live_observed = await _reports(clients, org_id)   # no cursor yet: the live aggregate
    assert live_usage["totals"]["total"] >= 5

    first = await rollup.refresh()
    assert first["caught_up"] is True
    calls = live_usage["totals"]["call"] + live_usage["totals"]["local_run"]
    assert await _folded(org_id) == calls and await _folded(other_id) == 1   # the 40-day-old row is outside

    # Rows the worker has not reached yet are read after the cursor, not lost and not doubled.
    now = utcnow_naive()
    await _add(_call(org_id, "a@example.dev", "exa.search", now - timedelta(seconds=5)),
               _call(org_id, "c@example.dev", "gh", now - timedelta(seconds=5), client="codex"))
    live_usage["totals"]["call"] += 2
    live_usage["totals"]["total"] += 2
    usage, observed = await _reports(clients, org_id)
    assert usage["ready"] is True
    assert usage["totals"] == live_usage["totals"]
    assert sorted(u["user_email"] for u in usage["by_user"]) == ["a@example.dev", "b@example.dev", "c@example.dev"]
    tools = {t["name"]: t["total"] for t in live_usage["by_tool"]}
    tools["exa.search"] += 1
    tools["gh"] += 1
    assert {t["name"]: t["total"] for t in usage["by_tool"]} == tools
    assert sum(d["total"] for d in usage["by_day"]) == live_usage["totals"]["total"]
    live = {(r["member"], r["client"]): r for r in live_observed}
    got = {(r["member"], r["client"]): r for r in observed}
    assert set(got) == set(live) | {("c@example.dev", "codex")}
    for pair, was in live.items():
        extra = 1 if pair == ("a@example.dev", "claude-code") else 0
        assert got[pair]["calls_30d"] == was["calls_30d"] + extra
        assert got[pair]["used_today"] == was["used_today"] + extra
        if not extra:
            assert got[pair]["last_seen"] == was["last_seen"]


async def test_a_rerun_or_a_capped_backfill_never_folds_a_row_twice(clients):
    org_id, other_id = await _team(clients)
    await _seed(org_id, other_id)
    capped = await rollup.refresh(max_rows=2, batch_rows=1)
    assert capped["caught_up"] is False and capped["rows"] == 2 and await _folded() <= 2
    while not (await rollup.refresh(max_rows=2, batch_rows=1))["caught_up"]:
        pass
    assert await _folded() == await _in_history()
    await rollup.refresh()
    assert await _folded() == await _in_history()


async def test_a_row_inside_the_lag_waits_for_the_next_run(clients):
    org_id, _ = await _team(clients)
    now = utcnow_naive()
    await _add(_call(org_id, "a@example.dev", "t", now - timedelta(minutes=5)),
               _call(org_id, "a@example.dev", "t", now - timedelta(seconds=5)),
               _call(org_id, "a@example.dev", "t", now - timedelta(minutes=5)))   # older, but a later id
    got = await rollup.refresh(now=now)
    assert got["rows"] == 1 and got["caught_up"] is True
    assert await _folded(org_id) == 1
    await rollup.refresh(now=now + timedelta(minutes=2))
    assert await _folded(org_id) == 3


async def test_reports_wait_for_the_first_backfill_and_name_where_history_begins(clients):
    org_id, _ = await _team(clients)
    await _add(_call(org_id, "a@example.dev", "t", utcnow_naive() - timedelta(minutes=5)))
    day = (utcnow_naive() - timedelta(days=rollup.HISTORY_DAYS - 1)).strftime("%Y-%m-%d")
    await _add(CallUsageCursor(id=rollup.CURSOR_ID, cursor_id=0, history_from=day))

    usage = (await clients.get(f"/orgs/{org_id}/usage?days=90")).json()
    assert usage["ready"] is False and usage["history_from"] == day and "totals" not in usage
    assert (await clients.get(f"/orgs/{org_id}/agents/observed")).json() == []

    await rollup.refresh()
    usage = (await clients.get(f"/orgs/{org_id}/usage?days=90")).json()
    assert usage["ready"] is True and usage["history_from"] == day and usage["days"] == 90
    assert usage["totals"]["call"] >= 1


async def test_a_new_cursor_starts_a_new_history_instead_of_adding_to_the_old_one(clients):
    org_id, other_id = await _team(clients)
    await _seed(org_id, other_id)
    await rollup.refresh()
    async with session_maker() as db:    # the documented fallback to the live aggregate
        await db.delete(await db.get(CallUsageCursor, rollup.CURSOR_ID))
        await db.commit()
    await rollup.refresh()
    assert await _folded() == await _in_history()


async def test_a_new_history_keeps_who_was_active_before_it(clients, monkeypatch):
    """Those call records may be gone. The days it does count are counted once."""
    org_id, _ = await _team(clients)

    async def whole_from(db):
        return datetime(2026, 10, 7)
    monkeypatch.setattr(rollup, "whole_from", whole_from)
    await _add(_call(org_id, "a@example.test", "t", datetime(2026, 10, 7, 12)),
               *(CallUsageDay(org_id=org_id, day=f"2026-10-0{day}", user_email="a@example.test", kind="call",
                              tool_name="t", client="claude-code", calls=1, last_at=datetime(2026, 10, day, 12))
                 for day in (6, 7)))
    await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 12))
    async with session_maker() as db:
        kept = (await db.execute(select(CallUsageDay.day, CallUsageDay.calls).where(
            CallUsageDay.org_id == org_id).order_by(CallUsageDay.day))).tuples().all()
    assert kept == [("2026-10-06", 1), ("2026-10-07", 1)]


async def test_overlapping_runs_never_fold_the_same_rows_twice(clients):
    org_id, _ = await _team(clients)
    await rollup.refresh()                 # the cursor exists; the race is over the next rows
    at = utcnow_naive() - timedelta(minutes=5)
    await _add(*(_call(org_id, "a@example.dev", "t", at) for _ in range(100)))
    later = utcnow_naive() + timedelta(minutes=2)   # past the lag for every row, the fixture's too
    await asyncio.gather(rollup.refresh(batch_rows=10, now=later), rollup.refresh(batch_rows=10, now=later))
    assert await _folded() == await _in_history()


async def test_a_team_deleted_during_a_fold_goes_whole_and_its_deletion_does_not_fail(clients):
    """The deletion has walked the day rows and not yet removed the team when the fold runs."""
    org_id, other_id = await _team(clients)
    await rollup.refresh()
    at = utcnow_naive() - timedelta(minutes=5)
    await _add(_call(other_id, "a@example.dev", "t", at), _call(org_id, "a@example.dev", "t", at))
    before = await _folded(org_id)
    if engine.dialect.name == "postgresql":
        async with session_maker() as db:
            await team_guard.exclusive(db, other_id, guard=team_guard.AUDIT_GUARD)
            out = await asyncio.wait_for(rollup.refresh(), 5)
            assert out["rows"] == 0 and not out["caught_up"]
            assert (await _folded(org_id), await _folded(other_id)) == (before, 0)
            await cascade_delete_org(await db.get(Org, other_id), db)
            await db.commit()
    else:
        async with session_maker() as db:
            await cascade_delete_org(await db.get(Org, other_id), db)
            await db.commit()
    assert (await rollup.refresh())["caught_up"]
    assert (await _folded(org_id), await _folded(other_id)) == (before + 1, 0)


async def _used_today(clients, org_id: int, email: str) -> dict[str, int]:
    """Today's count for `email` as the members list and the member's own `/usage/me` report it."""
    members = (await clients.get(f"/orgs/{org_id}/members")).json()
    listed = {m["email"]: m["used_today"] for m in members}[email]
    assert (await clients.get("/usage/me")).json()["used_today"] == listed
    return listed


async def test_todays_roster_counts_read_the_rollup_and_its_tail_once_caught_up(clients, monkeypatch):
    me = (await clients.get("/auth/me")).json()
    org_id, email = me["org_id"], me["email"]
    midnight = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0)
    now = midnight + timedelta(hours=12)   # every seeded "today" row stays inside one UTC day
    monkeypatch.setattr(orgs, "_day_start_utc", lambda: midnight)
    await _add(*(_call(org_id, email, "t", now - timedelta(minutes=5)) for _ in range(3)),
               _call(org_id, email, "t", now - timedelta(days=2)),
               _call(org_id, "someone-else@example.dev", "t", now - timedelta(minutes=5)))
    live = await _used_today(clients, org_id, email)   # no cursor yet: the audit table itself
    assert live >= 3

    await rollup.refresh(now=now + timedelta(minutes=2))
    await _add(_call(org_id, email, "t", now - timedelta(seconds=5)))   # after the cursor
    statements: list[str] = []

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        if "callrecord" in statement.lower():
            statements.append(statement.lower())

    event.listen(engine.sync_engine, "before_cursor_execute", record_sql)
    try:
        got = await _used_today(clients, org_id, email)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record_sql)
    assert got == live + 1
    grouped = [sql for sql in statements if "group by" in sql]
    assert grouped and all("callusagecursor" in sql for sql in grouped), statements
    assert not any("callrecord.user_email =" in sql for sql in statements), statements


async def test_the_tail_after_the_cursor_counts_only_from_the_first_day_on(clients):
    org_id, _ = await _team(clients)
    midnight = utcnow_naive().replace(hour=0, minute=0, second=0, microsecond=0)
    now = midnight + timedelta(hours=12)
    await _add(_call(org_id, "a@example.dev", "t", now - timedelta(hours=1)))
    await rollup.refresh(now=now)
    await _add(_call(org_id, "a@example.dev", "t", now - timedelta(minutes=1)),
               _call(org_id, "a@example.dev", "t", midnight - timedelta(minutes=1)))   # after the cursor, yesterday
    async with session_maker() as db:
        got = await call_usage.rows(db, org_id, midnight)
    assert sum(n for *_, n, _ in got) == 2
    assert {day for day, *_ in got} == {midnight.strftime("%Y-%m-%d")}


async def test_a_new_history_begins_with_the_first_day_call_records_hold_whole(clients, monkeypatch):
    """Also when `callrecord` is replaced while the first build is under way: it had read the 5th."""
    org_id, _ = await _team(clients)
    now, whole = datetime(2026, 10, 9, 12), []

    async def whole_from(db):
        return whole[0] if whole else None
    monkeypatch.setattr(rollup, "whole_from", whole_from)
    await _add(*(_call(org_id, "a@example.test", "t", datetime(2026, 10, day, 12)) for day in (5, 6, 7, 8)))
    assert not (await rollup.refresh(session_maker, now=now, max_rows=1))["caught_up"]
    async with session_maker() as db:
        await db.execute(delete(CallRecord).where(CallRecord.created_at < datetime(2026, 10, 6, 13)))
        await db.commit()
    whole.append(datetime(2026, 10, 7))
    await rollup.refresh(session_maker, now=now)
    async with session_maker() as db:
        assert (await db.get(CallUsageCursor, rollup.CURSOR_ID)).history_from == "2026-10-07"
        assert sum(n for *_, n, _ in await call_usage.rows(db, org_id, datetime(2026, 10, 7))) == 2
    whole[0] = datetime(2026, 10, 9)                      # a history that was built does not get shorter
    await rollup.refresh(session_maker, now=now)
    async with session_maker() as db:
        assert (await db.get(CallUsageCursor, rollup.CURSOR_ID)).history_from == "2026-10-07"


BEGINS, SEEN = datetime(2026, 9, 9), datetime(2026, 8, 2, 3)   # of the history, and before it


async def _member(org_id: int, email: str) -> None:
    async with session_maker() as db:
        db.add(user := User(email=email))
        await db.flush()
        db.add(Membership(user_id=user.id, org_id=org_id, token_hash=email, created_at=datetime(2026, 7, 1)))
        await db.execute(update(Org).where(Org.id == org_id).values(created_at=datetime(2026, 7, 1)))
        await db.commit()


async def _keep(factory=session_maker, **options) -> dict:
    return await rollup.keep_last_seen(session_maker, factory, on_primary=True, **options)


async def _kept(org_id: int) -> list[tuple]:
    async with session_maker() as db:
        return (await db.execute(select(CallUsageDay.user_email, CallUsageDay.kind, CallUsageDay.last_at).where(
            CallUsageDay.org_id == org_id, CallUsageDay.day < f"{BEGINS:%Y-%m-%d}")
            .order_by(CallUsageDay.user_email))).tuples().all()


async def test_the_last_activity_of_a_member_idle_since_before_the_history_is_kept(clients):
    org_id, other_id = await _team(clients)
    for email in ("idle@x.dev", "busy@x.dev", "never@x.dev"):
        await _member(org_id, email)
    await _add(_call(org_id, "idle@x.dev", "t", datetime(2026, 8, 1)),
               _call(org_id, "idle@x.dev", "-", SEEN, kind="checkin"),
               _call(other_id, "never@x.dev", "t", SEEN),
               _call(org_id, "busy@x.dev", "t", SEEN), _call(org_id, "busy@x.dev", "t", datetime(2026, 10, 8)))
    with pytest.raises(RuntimeError, match="usage rollup"):
        await _keep()
    await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 12))
    assert [(await _keep(page=1))["kept"] for _ in range(2)] == [1, 0]
    assert await _kept(org_id) == [("idle@x.dev", "checkin", SEEN)]
    async with session_maker() as db:
        assert {row[1] for row in await call_usage.rows(db, org_id, BEGINS)} == {"busy@x.dev"}, "no report counts it"


async def test_a_team_whose_only_agent_is_gone_keeps_its_last_activity(clients):
    """The member's own row is older: the team was last active through an agent that was revoked since."""
    _, org_id = await _team(clients)
    await _member(org_id, "owner@x.dev")
    await _add(_call(org_id, "owner@x.dev", "t", datetime(2026, 8, 1)),
               _call(org_id, "revoked@agents.treg.local", "-", SEEN, kind="checkin"),
               _call(org_id, "", "oauth.refresh_reuse", datetime(2026, 8, 3)))
    await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 12))
    assert (await _keep())["kept"] == 2
    assert await _kept(org_id) == [("owner@x.dev", "call", datetime(2026, 8, 1)),
                                   ("revoked@agents.treg.local", "checkin", SEEN)]


async def test_the_last_activity_is_not_read_from_the_primary_unasked(clients):
    with pytest.raises(RuntimeError, match="on-primary"):
        await rollup.keep_last_seen(session_maker, session_maker)


async def _idle_team(clients) -> int:
    _, org_id = await _team(clients)
    await _member(org_id, "idle@x.dev")
    await _add(_call(org_id, "idle@x.dev", "t", SEEN))
    await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 12))
    return org_id


async def _delete_team(org_id: int) -> None:
    async with session_maker() as db:
        await cascade_delete_org(await db.get(Org, org_id), db)
        await db.commit()


@pytest.mark.parametrize("before", ["insert into callusageday", "commit"])
async def test_a_team_deleted_while_its_last_activity_is_written_is_gone_whole(clients, before):
    """The deletion begins once the command has seen the team: it must wait, and neither side fails."""
    org_id = await _idle_team(clients)
    deletion = []

    class Session(type(session_maker())):
        async def _start(self, step: str) -> None:
            if step.startswith(before) and not deletion:
                deletion.append(asyncio.create_task(_delete_team(org_id)))
                await asyncio.sleep(0.3)

        async def execute(self, statement, *args, **options):
            await self._start(str(statement).lower())
            return await super().execute(statement, *args, **options)

        async def commit(self):
            await self._start("commit")
            await super().commit()

    assert (await _keep(async_sessionmaker(engine, class_=Session, expire_on_commit=False)))["kept"] == 1
    await deletion[0]
    async with session_maker() as db:
        assert await db.get(Org, org_id) is None
        assert (await db.execute(select(CallUsageDay).where(CallUsageDay.org_id == org_id))).first() is None


async def test_a_new_team_with_a_deleted_teams_id_gets_none_of_its_activity(clients):
    """SQLite gives the last id again; here the new team takes it after the reading."""
    org_id = await _idle_team(clients)
    replaced = []

    class Session(type(session_maker())):
        async def execute(self, statement, *args, **options):
            if str(statement).lower().startswith("update callusagecursor") and not replaced:
                replaced.append(org_id)
                await _delete_team(org_id)
                async with session_maker() as db:
                    db.add(Org(id=org_id, name="New", slug="new-team"))
                    await db.commit()
            return await super().execute(statement, *args, **options)

    assert (await _keep(async_sessionmaker(engine, class_=Session, expire_on_commit=False)))["kept"] == 0
    assert replaced and await _kept(org_id) == []


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="SQLite has one writer at a time")
async def test_a_team_being_deleted_is_skipped_and_no_balance_update_waits(clients):
    org_id = await _idle_team(clients)
    async with session_maker() as db:
        await team_guard.exclusive(db, org_id, guard=team_guard.AUDIT_GUARD)
        out = await asyncio.wait_for(_keep(), 5)
        assert out["skipped"] >= 1 and out["kept"] == 0
    updated = []

    class Session(type(session_maker())):
        async def commit(self):
            async with session_maker() as db:
                await db.execute(text("SET LOCAL lock_timeout = '500ms'"))
                updated.append((await db.execute(update(Org).where(Org.id == org_id).values(
                    balance_micro=Org.balance_micro + 1))).rowcount)
                await db.commit()
            await super().commit()
    assert (await _keep(async_sessionmaker(engine, class_=Session, expire_on_commit=False)))["kept"] == 1
    assert set(updated) == {1}
