"""The spend rollup behind the Team page's "Spent" column and the Usage spend chart:
`treg-worker spend rollup`.

What these pin: that the rollup equals the ledger (per key plus the not-attributed line is the
ledger's settle total, and no other team's money is in it); that a re-run, an overlapping run or a
capped backfill never counts an entry twice; that an entry inside the lag waits; and that the
daily recount replaces what the fold got wrong instead of adding to it, and leaves alone a team it
could not change.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, text

from treg import crypto
from treg.application import key_spend_rollup as rollup
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import ApiKeySpendCursor, ApiKeySpendDay, CallRecord, LedgerEntry, Org

NOW = datetime(2026, 10, 9, 12)


def _entry(org_id: int, call_id: str | None, amount: int, at: datetime, *, kind: str = "settle",
           endpoint: str = "exa.search") -> LedgerEntry:
    return LedgerEntry(id=crypto.new_token()[:32], org_id=org_id, kind=kind, amount_micro=amount,
                       call_id=call_id, endpoint_id=endpoint or None, created_at=at)


def _record(org_id: int, call_ref: str, key_id: int | None, at: datetime) -> CallRecord:
    # A cost the ledger contradicts, so a total read from the audit table would be visibly wrong.
    return CallRecord(org_id=org_id, user_email="a@example.dev", tool_name="t", method="GET",
                      path="/", status_code=200, call_ref=call_ref, api_key_id=key_id,
                      cost_charged_micro=999_999, created_at=at)


async def _orgs(clients) -> tuple[int, int]:
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    async with session_maker() as db:
        other = Org(name="Other", slug="other-rollup")
        db.add(other)
        await db.commit()
        return org_id, other.id


async def _add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


async def _rows(org_id: int) -> dict[tuple[str, int, str], tuple[int, int]]:
    async with session_maker() as db:
        got = (await db.execute(select(ApiKeySpendDay).where(ApiKeySpendDay.org_id == org_id))).scalars().all()
    return {(r.day, r.api_key_id, r.endpoint_id): (r.spent_micro, r.charges) for r in got}


async def _ledger_total(org_id: int, since: datetime) -> int:
    async with session_maker() as db:
        total = (await db.execute(select(func.sum(LedgerEntry.amount_micro)).where(
            LedgerEntry.org_id == org_id, LedgerEntry.kind == "settle",
            LedgerEntry.created_at >= since))).scalar_one()
    return -int(total or 0)


async def test_rollup_attributes_like_the_ledger_and_adds_up_to_it(clients):
    org_id, other = await _orgs(clients)
    day = datetime(2026, 10, 5, 9)
    await _add(
        _record(org_id, "c1", 1, day), _entry(org_id, "c1", -1_500, day, kind="reserve"),
        _entry(org_id, "c1", -1_000, day),
        # an overflow hold and a routed attempt settle under suffixed ids: the parent's row keys them
        _entry(org_id, "c1:overflow", -20, day), _entry(org_id, "c1:r1", -7, day, endpoint="tavily.search"),
        # two audit rows for one call still key it once
        _record(org_id, "c3", 2, day), _record(org_id, "c3", 2, day), _entry(org_id, "c3", -300, day),
        # not attributed: no audit row, an audit row without a key, no call id at all
        _entry(org_id, "lost", -50, day), _record(org_id, "keyless", None, day),
        _entry(org_id, "keyless", -5, day), _entry(org_id, None, -1, day, endpoint=""),
        # a zero settle moved no money and is no charge
        _record(org_id, "free", 1, day), _entry(org_id, "free", 0, day),
        # another team's audit row under a colliding ref never keys this team's charge, and its
        # own charge lands on its own rows
        _record(other, "lost", 9, day), _entry(other, "c1", -100_000, day),
        # older than the 31-day history: never folded
        _record(org_id, "old", 1, datetime(2026, 9, 1)), _entry(org_id, "old", -7_000, datetime(2026, 9, 1)),
        _entry(org_id, None, 1_000_000, day, kind="grant"),
    )

    result = await rollup.refresh(session_maker, now=NOW)

    assert result["caught_up"]
    assert await _rows(org_id) == {
        ("2026-10-05", 1, "exa.search"): (1_020, 2),
        ("2026-10-05", 1, "tavily.search"): (7, 1),
        ("2026-10-05", 2, "exa.search"): (300, 1),
        ("2026-10-05", 0, "exa.search"): (55, 2),
        ("2026-10-05", 0, ""): (1, 1),
    }
    assert sum(v[0] for v in (await _rows(org_id)).values()) == await _ledger_total(org_id, datetime(2026, 9, 9))
    assert await _rows(other) == {("2026-10-05", 0, "exa.search"): (100_000, 1)}
    async with session_maker() as db:
        cursor = await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)
    assert cursor.history_from == "2026-09-09" and cursor.caught_up_at == NOW


async def test_a_rerun_and_a_capped_backfill_never_count_twice(clients):
    org_id, _ = await _orgs(clients)
    start = datetime(2026, 9, 20)
    entries = []
    for i in range(37):
        at = start + timedelta(hours=7 * i)
        entries += [_record(org_id, f"k{i}", 1 + i % 3, at), _entry(org_id, f"k{i}", -(100 + i), at)]
    # Several entries on one instant: the (created_at, id) watermark must not skip or repeat them.
    tie = datetime(2026, 10, 1, 8)
    entries += [_entry(org_id, f"tie{i}", -1_000, tie) for i in range(6)]
    await _add(*entries)

    runs = 0
    while True:
        runs += 1
        result = await rollup.refresh(session_maker, now=NOW, max_rows=5, batch_rows=2)
        if result["caught_up"]:
            break
    assert runs > 5      # the first backfill took several capped runs
    again = await rollup.refresh(session_maker, now=NOW)
    assert again["rows"] == 0

    rows = await _rows(org_id)
    assert sum(v[0] for v in rows.values()) == await _ledger_total(org_id, start)
    assert sum(v[1] for v in rows.values()) == 43


async def test_an_entry_inside_the_lag_waits_for_the_next_run(clients):
    org_id, _ = await _orgs(clients)
    await _add(_entry(org_id, "a", -10, NOW - timedelta(minutes=10)),
               _entry(org_id, "b", -20, NOW - timedelta(minutes=1)))
    first = await rollup.refresh(session_maker, now=NOW)
    assert first["rows"] == 1
    assert sum(v[0] for v in (await _rows(org_id)).values()) == 10
    later = await rollup.refresh(session_maker, now=NOW + rollup.LAG)
    assert later["rows"] == 1
    assert sum(v[0] for v in (await _rows(org_id)).values()) == 30


async def test_the_daily_recount_replaces_what_the_fold_got_wrong(clients, caplog):
    org_id, _ = await _orgs(clients)
    day = datetime(2026, 10, 8, 10)
    await _add(_record(org_id, "a", 1, day), _entry(org_id, "a", -100, day),
               _entry(org_id, "b", -40, day))           # its audit row is not there yet
    await rollup.refresh(session_maker, now=day + timedelta(hours=1))
    assert await _rows(org_id) == {("2026-10-08", 1, "exa.search"): (100, 1),
                                   ("2026-10-08", 0, "exa.search"): (40, 1)}

    # Behind the fold's back: the late audit row now keys "b", and a settle committed after the
    # watermark had passed its timestamp.
    late = day - timedelta(hours=1)
    await _add(_record(org_id, "b", 2, day), _entry(org_id, "c", -5, late))
    caplog.set_level(logging.WARNING, logger="treg.spend")
    next_day = datetime(2026, 10, 9, 1)
    result = await rollup.refresh(session_maker, now=next_day)

    assert result["recounted"] == 1
    assert await _rows(org_id) == {("2026-10-08", 1, "exa.search"): (100, 1),
                                   ("2026-10-08", 2, "exa.search"): (40, 1),
                                   ("2026-10-08", 0, "exa.search"): (5, 1)}
    assert "recount differs" in caplog.text
    # Once a day: a second run that day does not recount, and nothing is added twice. (The next
    # day's recount still covers the 8th, so this late entry is repaired then.)
    await _add(_entry(org_id, "d", -1, late))
    again = await rollup.refresh(session_maker, now=next_day + timedelta(hours=1))
    assert again["recounted"] == 0
    assert sum(v[0] for v in (await _rows(org_id)).values()) == 145
    await rollup.refresh(session_maker, now=next_day + timedelta(days=1))
    assert sum(v[0] for v in (await _rows(org_id)).values()) == 146


async def _three_teams(clients) -> list[int]:
    org_id, other = await _orgs(clients)
    async with session_maker() as db:
        third = Org(name="Third", slug="third-rollup")
        db.add(third)
        await db.commit()
        orgs = [org_id, other, third.id]
    day = datetime(2026, 10, 8, 10)
    await _add(*[_entry(o, f"{o}-a", -100, day) for o in orgs])
    await rollup.refresh(session_maker, now=day + timedelta(hours=1))
    # Behind the fold's back, one late charge per team: only a recount picks it up.
    await _add(*[_entry(o, f"{o}-late", -5, day - timedelta(hours=1)) for o in orgs])
    return orgs


def _whole_from(monkeypatch, day: datetime) -> None:
    async def whole_from(db):
        return day
    monkeypatch.setattr(rollup, "whole_from", whole_from)


async def test_the_recount_leaves_the_days_alone_whose_calls_are_gone(clients, monkeypatch):
    """Each day's charges were folded while their calls were there. Then `callrecord` begins later, as
    after retention or the swap of alembic 0169: a recount would book them to no key, for good."""
    org_id, _ = await _orgs(clients)
    await _add(_record(org_id, "first", 1, datetime(2026, 10, 6, 22)))
    for day in (5, 6, 7, 8):
        at = datetime(2026, 10, day, 23, 50)
        settled = at + timedelta(minutes=20)   # after midnight, on the next day
        await _add(_record(org_id, f"c{day}", 1, at), _entry(org_id, f"c{day}", -5, settled))
    await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 0, 1))   # folded, not yet recounted
    before = await _rows(org_id)
    assert before == {(f"2026-10-0{day}", 1, "exa.search"): (5, 1) for day in (6, 7, 8)}
    async with session_maker() as db:
        await db.execute(delete(CallRecord).where(CallRecord.call_ref.in_(["c5", "c6"])))
        await db.commit()
    _whole_from(monkeypatch, datetime(2026, 10, 7))
    # The 7th is whole now, so the charges of the 8th can be recounted: here one the fold had passed.
    await _add(_entry(org_id, "c7", -2, datetime(2026, 10, 8, 0, 5)))
    result = await rollup.refresh(session_maker, now=NOW)
    assert result["recounted"] == 1
    after = await _rows(org_id)
    assert after[("2026-10-07", 1, "exa.search")] == (5, 1)
    assert after[("2026-10-08", 1, "exa.search")] == (7, 2)
    assert not [row for row in after if row[1] == rollup.NOT_ATTRIBUTED]


async def test_a_plain_table_is_recounted_however_late_it_begins(clients, monkeypatch):
    """The audit row of a team's first call was lost. Nothing was left out of the table since, so the
    late first row is no reason to leave a day alone."""
    org_id, _ = await _orgs(clients)
    monkeypatch.setattr(get_settings(), "callrecord_retention_days", 1)   # a plain table drops nothing
    async with session_maker() as db:
        (await db.get(Org, org_id)).first_call_at = datetime(2026, 10, 6, 22)
        await db.commit()
    await _add(_record(org_id, "one", 7, datetime(2026, 10, 7, 1)), _entry(org_id, "one", -5, datetime(2026, 10, 7, 23)))
    await rollup.refresh(session_maker, now=datetime(2026, 10, 8, 0, 1))
    await _add(_entry(org_id, "one", -2, datetime(2026, 10, 7, 22)))   # behind the fold
    assert (await rollup.refresh(session_maker, now=datetime(2026, 10, 8, 12)))["recounted"] == 1
    assert await _rows(org_id) == {("2026-10-07", 7, "exa.search"): (7, 2)}


async def test_an_overlapping_run_never_starts_the_same_recount(clients, monkeypatch):
    orgs = await _three_teams(clients)
    next_day = datetime(2026, 10, 9, 1)
    real = rollup._recount_team
    calls: list[int] = []
    overlapped: list[dict] = []

    async def slow_team(session_factory, org_id, *args, **kw):
        calls.append(org_id)
        if len(calls) == 1:
            # The next cron fires while this run is still on its first team.
            overlapped.append(await rollup.refresh(session_maker, now=next_day + timedelta(minutes=5)))
        return await real(session_factory, org_id, *args, **kw)
    monkeypatch.setattr(rollup, "_recount_team", slow_team)

    first = await rollup.refresh(session_maker, now=next_day)

    assert overlapped[0]["recounted"] == 0
    assert calls == orgs                     # each team once: the overlapping run started none
    assert first["recounted"] == 3
    for org_id in orgs:
        assert sum(v[0] for v in (await _rows(org_id)).values()) == 105
    async with session_maker() as db:
        cursor = await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)
    assert cursor.recounted_on == "2026-10-09" and cursor.recount_owner is None


async def test_a_capped_recount_resumes_where_the_last_run_stopped(clients, monkeypatch):
    orgs = await _three_teams(clients)
    next_day = datetime(2026, 10, 9, 1)
    calls: list[int] = []
    real = rollup._recount_team

    async def counted(session_factory, org_id, *args, **kw):
        calls.append(org_id)
        return await real(session_factory, org_id, *args, **kw)
    monkeypatch.setattr(rollup, "_recount_team", counted)

    for minute in range(3):   # no time to spare: one team per run, then the lease is handed back
        await rollup.refresh(session_maker, now=next_day + timedelta(minutes=5 * minute), max_recount_seconds=0)
        async with session_maker() as db:
            cursor = await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)
        assert cursor.recount_owner is None
        assert (cursor.recounted_on == "2026-10-09") is (minute == 2)
    assert calls == orgs
    again = await rollup.refresh(session_maker, now=next_day + timedelta(hours=1))
    assert again["recounted"] == 0 and calls == orgs
    for org_id in orgs:
        assert sum(v[0] for v in (await _rows(org_id)).values()) == 105


async def _attributed_teams(clients) -> list[int]:
    """Three teams whose one charge of the 8th is folded under its key: nothing to repair."""
    orgs = await _three_teams(clients)
    async with session_maker() as db:
        for table in (LedgerEntry, ApiKeySpendDay, ApiKeySpendCursor):
            await db.execute(delete(table))
        await db.commit()
    day = datetime(2026, 10, 8, 10)
    await _add(*[row for o in orgs for row in (_record(o, f"{o}-k", 1, day), _entry(o, f"{o}-k", -100, day))])
    await rollup.refresh(session_maker, now=day + timedelta(hours=1))
    return orgs


def _count_recounts(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = rollup._recount_team

    async def counted(session_factory, org_id, *args, **kw):
        calls.append(org_id)
        return await real(session_factory, org_id, *args, **kw)
    monkeypatch.setattr(rollup, "_recount_team", counted)
    return calls


@pytest.mark.parametrize("page", [1, 2, 200])
async def test_only_a_team_a_recount_can_change_is_recounted(clients, monkeypatch, page):
    """A team whose folded totals are the ledger's and whose charges all have a key is left alone; a
    late settle or a charge without a key makes a team recounted, whatever page it falls in. A zero
    settle is no charge and no difference."""
    monkeypatch.setattr(rollup, "RECOUNT_PAGE", page)
    first, second, third = await _attributed_teams(clients)
    day = datetime(2026, 10, 8, 10)
    await _add(_entry(first, "zero", 0, day), _entry(second, "late", -5, day - timedelta(hours=1)),
               _entry(third, "keyless", -7, day + timedelta(hours=2)))
    await rollup.refresh(session_maker, now=day + timedelta(hours=3))     # folds the keyless charge
    await _add(_record(third, "keyless", 4, day))                          # its audit row comes late
    calls = _count_recounts(monkeypatch)

    result = await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 1))

    assert calls == [second, third] and result["recounted"] == 1
    assert await _rows(first) == {("2026-10-08", 1, "exa.search"): (100, 1)}
    assert sum(v[0] for v in (await _rows(second)).values()) == 105
    assert await _rows(third) == {("2026-10-08", 1, "exa.search"): (100, 1),
                                  ("2026-10-08", 4, "exa.search"): (7, 1)}
    async with session_maker() as db:
        assert (await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)).recounted_on == "2026-10-09"


async def test_the_check_is_planned_with_its_own_teams_on_postgres(clients):
    """No mocks: the setting is accepted, holds for the check's query, and ends with its transaction."""
    orgs = await _attributed_teams(clients)
    show = text("SELECT current_setting('plan_cache_mode')")
    async with session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("requires PostgreSQL (TREG_TEST_DB_URL)")
        page = await rollup._folded_page(db, ["2026-10-07", "2026-10-08"], 0)
        assert [team[0] for team in page] == orgs
        assert await rollup._to_recount(db, page, datetime(2026, 10, 7), datetime(2026, 10, 9)) == []
        assert (await db.execute(show)).scalar() == "force_custom_plan"
        await db.commit()
        assert (await db.execute(show)).scalar() == "auto"


async def test_a_run_with_no_time_left_still_moves_past_teams_found_right(clients, monkeypatch):
    """Teams found right are recorded as done, a group at a time, so the next run starts after them."""
    orgs = await _attributed_teams(clients)
    monkeypatch.setattr(rollup, "RECOUNT_CHECK_CHARGES", 1)               # each team is its own group
    calls = _count_recounts(monkeypatch)
    for minute, org_id in enumerate(orgs):
        await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 1, minute), max_recount_seconds=0)
        async with session_maker() as db:
            cursor = await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)
        assert cursor.recount_after_org == org_id and cursor.recount_owner is None
        assert (cursor.recounted_on == "2026-10-09") is (org_id == orgs[-1])
    assert calls == []


async def test_a_dead_runs_recount_lease_expires(clients):
    orgs = await _three_teams(clients)
    next_day = datetime(2026, 10, 9, 1)
    async with session_maker() as db:
        cursor = await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)
        cursor.recount_day, cursor.recount_owner = "2026-10-09", "dead-run"
        cursor.recount_lease_until = next_day + timedelta(minutes=10)
        db.add(cursor)
        await db.commit()
    assert (await rollup.refresh(session_maker, now=next_day))["recounted"] == 0
    assert (await rollup.refresh(session_maker, now=next_day + timedelta(minutes=11)))["recounted"] == 3
    for org_id in orgs:
        assert sum(v[0] for v in (await _rows(org_id)).values()) == 105


async def test_the_watermark_bound_selects_exactly_the_entries_after_it(clients):
    """`_after` is the index-friendly form of "(created_at, id) > watermark": the same rows as the
    old OR form, including every entry that shares the watermark's instant. Both run in the
    database, whose collation orders the ids."""
    import random
    from sqlalchemy import and_, or_, select as sql_select

    org_id, _ = await _orgs(clients)
    rnd = random.Random(3)
    instants = [datetime(2026, 10, 1, 8) + timedelta(seconds=rnd.randint(0, 5)) for _ in range(60)]
    await _add(*[_entry(org_id, f"w{i}", -1, at) for i, at in enumerate(instants)])
    async with session_maker() as db:
        def ids(clause):
            return sql_select(LedgerEntry.id).where(*clause).order_by(LedgerEntry.created_at, LedgerEntry.id)
        ordered = (await db.execute(sql_select(LedgerEntry.created_at, LedgerEntry.id)
                                    .order_by(LedgerEntry.created_at, LedgerEntry.id))).all()
        for at, entry_id in [ordered[0], ordered[17], ordered[30], ordered[-1], (datetime(2026, 10, 1, 8, 0, 2), "")]:
            old = [or_(LedgerEntry.created_at > at, and_(LedgerEntry.created_at == at, LedgerEntry.id > entry_id))]
            want = (await db.execute(ids(old))).scalars().all()
            got = (await db.execute(ids(rollup._after(at, entry_id)))).scalars().all()
            assert got == want


async def test_a_replica_short_of_the_batch_stops_the_fold_and_resumes_once_replayed(clients, monkeypatch):
    """The keys are read on the replica only once it has replayed the primary's WAL to where it
    was when the batch was read. Short of it, the run stops, folds nothing and keeps its place;
    once it has replayed, with no further write on the primary, the next run folds the same
    entries (an idle primary never reads as a lagging replica)."""
    from contextlib import asynccontextmanager

    org_id, _ = await _orgs(clients)
    day = datetime(2026, 10, 5, 9)
    await _add(_record(org_id, "c1", 1, day), _entry(org_id, "c1", -1_000, day))
    replayed, asked = False, []

    async def primary_lsn(db):
        return 0x16B3748

    async def replica_replayed(db, lsn):
        asked.append(lsn)
        return replayed

    @asynccontextmanager
    async def replica():
        async with session_maker() as db:
            yield db
    monkeypatch.setattr(rollup, "_primary_lsn", primary_lsn)
    monkeypatch.setattr(rollup, "_replayed", replica_replayed)
    monkeypatch.setattr(rollup, "MAX_REPLAY_WAIT", 0.0)
    stopped = await rollup.refresh(session_maker, now=NOW, read_session_factory=replica)
    assert stopped["replica_behind"] and not stopped["caught_up"] and stopped["rows"] == 0
    assert asked == [0x16B3748] and await _rows(org_id) == {}

    replayed = True
    resumed = await rollup.refresh(session_maker, now=NOW, read_session_factory=replica)
    assert not resumed["replica_behind"] and resumed["caught_up"]
    assert await _rows(org_id) == {("2026-10-05", 1, "exa.search"): (1_000, 1)}


async def test_a_recount_waits_for_one_wal_position_per_run(clients, monkeypatch):
    """The recount's days are over: a replica that holds what the primary had when the run began it
    is enough for every team, however far the primary has moved since."""
    from contextlib import asynccontextmanager

    orgs = await _three_teams(clients)
    position, asked = 100, []

    async def primary_lsn(db):
        nonlocal position
        position += 1
        return position

    async def replica_replayed(db, lsn):
        asked.append(lsn)
        return lsn <= 102      # the fold's one batch, then the recount's position

    @asynccontextmanager
    async def replica():
        async with session_maker() as db:
            yield db
    monkeypatch.setattr(rollup, "_primary_lsn", primary_lsn)
    monkeypatch.setattr(rollup, "_replayed", replica_replayed)
    monkeypatch.setattr(rollup, "MAX_REPLAY_WAIT", 0.0)
    result = await rollup.refresh(session_maker, now=datetime(2026, 10, 9, 1), read_session_factory=replica)
    assert result["recounted"] == 3 and set(asked) == {102}   # the fold's batch was empty: no lookup
    for org_id in orgs:
        assert sum(v[0] for v in (await _rows(org_id)).values()) == 105


async def test_a_batch_reads_its_entries_then_the_wal_position_then_locks(clients, monkeypatch):
    """The position is read after the batch's ledger entries, so the replica must hold every
    audit row committed before they were read, and before the cursor lock, whose own WAL an idle
    primary may not flush while the batch holds it."""
    from contextlib import asynccontextmanager

    from sqlalchemy import event

    org_id, _ = await _orgs(clients)
    day = datetime(2026, 10, 5, 9)
    await _add(_record(org_id, "c1", 1, day), _entry(org_id, "c1", -1_000, day))
    order: list[str] = []
    real_cursor = rollup._cursor

    async def primary_lsn(db):
        order.append("lsn")
        return 0x16B3748

    async def cursor(db, at):
        order.append("lock")
        return await real_cursor(db, at)

    def statement(conn, cursor_, sql, params, context, executemany):
        if "FROM ledgerentry" in sql:
            order.append("entries")

    @asynccontextmanager
    async def replica():
        async with session_maker() as db:
            yield db
    monkeypatch.setattr(rollup, "_primary_lsn", primary_lsn)
    monkeypatch.setattr(rollup, "_cursor", cursor)
    monkeypatch.setattr(rollup, "_replayed", lambda db, lsn: asyncio.sleep(0, True))
    engine = session_maker.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", statement)
    try:
        result = await rollup.refresh(session_maker, now=NOW, batch_rows=1, read_session_factory=replica)
    finally:
        event.remove(engine, "before_cursor_execute", statement)
    assert result["rows"] == 1 and result["caught_up"]
    assert order[:6] == ["entries", "lsn", "lock"] * 2      # two batches


async def test_a_batch_whose_cursor_moved_before_its_lock_reads_again(clients, monkeypatch):
    """Another run may fold between a batch's read and its lock; the batch then reads again from
    the moved watermark instead of folding the same entries twice."""
    org_id, _ = await _orgs(clients)
    day = datetime(2026, 10, 5, 9)
    await _add(_record(org_id, "c1", 1, day), _entry(org_id, "c1", -1_000, day))
    real_cursor = rollup._cursor
    raced = False

    async def cursor(db, at):
        nonlocal raced
        if not raced:
            raced = True
            await rollup.refresh(session_maker, now=NOW, read_session_factory=session_maker)
        return await real_cursor(db, at)
    monkeypatch.setattr(rollup, "_cursor", cursor)
    result = await rollup.refresh(session_maker, now=NOW, read_session_factory=session_maker)
    assert raced and result["rows"] == 0 and result["caught_up"]
    assert await _rows(org_id) == {("2026-10-05", 1, "exa.search"): (1_000, 1)}


async def test_with_no_replica_a_batch_reads_its_keys_on_its_own_session(clients):
    """No replica configured: the read session is the primary's pool. The fold reads the keys on
    the batch's own session, so a one-connection pool never waits on itself."""
    from contextlib import asynccontextmanager

    org_id, _ = await _orgs(clients)
    day = datetime(2026, 10, 5, 9)
    await _add(_record(org_id, "c1", 1, day), _entry(org_id, "c1", -1_000, day))
    open_now, most = 0, 0

    @asynccontextmanager
    async def one_pool():
        nonlocal open_now, most
        open_now += 1
        most = max(most, open_now)
        try:
            async with session_maker() as db:
                yield db
        finally:
            open_now -= 1
    result = await rollup.refresh(one_pool, now=NOW, read_session_factory=one_pool)
    assert result["caught_up"] and most == 1
    assert await _rows(org_id) == {("2026-10-05", 1, "exa.search"): (1_000, 1)}


async def test_the_replay_check_runs_its_sql_on_postgres(clients):
    """No mocks: the WAL position is read as a native pg_lsn and bound back the same way, and a
    run reading its keys through a separate session keys the charge. A caught-up reader (here the
    primary itself) passes at once."""
    from contextlib import asynccontextmanager

    async with session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("requires PostgreSQL (TREG_TEST_DB_URL)")
        lsn = await rollup._primary_lsn(db)
        assert isinstance(lsn, int) and await rollup._replayed(db, lsn)
    org_id, _ = await _orgs(clients)
    day = datetime(2026, 10, 5, 9)
    await _add(_record(org_id, "c1", 19, day), _entry(org_id, "c1", -123, day))

    @asynccontextmanager
    async def reader():
        async with session_maker() as db:
            yield db
    result = await rollup.refresh(session_maker, now=NOW, read_session_factory=reader)
    assert result["caught_up"] and not result["replica_behind"]
    assert await _rows(org_id) == {("2026-10-05", 19, "exa.search"): (123, 1)}


@pytest.mark.parametrize("rows_first", [None, 1])
async def test_a_new_history_begins_where_the_keys_of_its_charges_are_known(clients, monkeypatch, rows_first):
    """`callrecord` is whole from the 6th: a charge of the 6th can be of a call it does not hold. Also when
    it is replaced while the first build is under way."""
    org_id, _ = await _orgs(clients)
    await _add(_record(org_id, "c5", 1, datetime(2026, 10, 5, 9)), _entry(org_id, "c5", -3, datetime(2026, 10, 5, 9)),
               _entry(org_id, "gone", -9, datetime(2026, 10, 6, 1)),
               _record(org_id, "c7", 1, datetime(2026, 10, 7, 9)), _entry(org_id, "c7", -5, datetime(2026, 10, 7, 9)))
    if rows_first:
        assert not (await rollup.refresh(session_maker, now=NOW, max_rows=rows_first))["caught_up"]
    _whole_from(monkeypatch, datetime(2026, 10, 6))
    assert (await rollup.refresh(session_maker, now=NOW))["caught_up"]
    async with session_maker() as db:
        begins = (await db.get(ApiKeySpendCursor, rollup.CURSOR_ID)).history_from
    assert begins == "2026-10-07"
    assert {key: row for key, row in (await _rows(org_id)).items() if key[0] >= begins} \
        == {("2026-10-07", 1, "exa.search"): (5, 1)}
