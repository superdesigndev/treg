"""A close sent as one statement leaves exactly what the statement-by-statement close leaves.

Every history below runs twice, on two equal teams, through the application's own closes
(`_platform_settle`, `close_deferred`): once with `money_one_statement` off and once with it on.
After every step the two teams' money rows are compared, the ledger's `meta` as the text stored.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from datetime import timedelta

import pytest
from asyncpg.exceptions import TooManyConnectionsError
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError

from conftest import statements_seen
from treg.application.call import allowance as allowance_runtime
from treg.application.call import settle as call_settle
from treg.application.call.resolve import MarketplaceCall
from treg.application.call.settle import DeferredSettle, close_deferred
from treg.config import get_settings
from treg.domain import money as ledger
from treg.domain.money import allowance
from treg.infra import empty_balance
from treg.infra import money_session as money_session_module
from treg.infra.db import reset_db, session_maker
from treg.infra.money_session import money_session
from treg.models import CreditBlock, Hold, LedgerEntry, Org

ENDPOINT = "provider.operation"
KINDS = ("promotional", "referral", "bonus", "campaign", "earned", "purchased", "a_kind_of_tomorrow")


@pytest.fixture
async def postgres(monkeypatch):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires an isolated PostgreSQL database via TREG_TEST_DB_URL")
    await reset_db()
    monkeypatch.setattr(get_settings(), "platform_margin", 0)
    return monkeypatch


class Side:
    """One of the two teams, with the maker it pays, closing its calls one way."""

    def __init__(self, name: str, one_statement: bool, monkeypatch) -> None:
        self.name, self.one_statement, self.monkeypatch = name, one_statement, monkeypatch
        self.blocks: list[str] = []

    def call(self, number) -> str:
        return f"{self.name}-call-{number}"

    async def open(self) -> None:
        async with session_maker() as db:
            for role in ("payer", "maker"):
                org = Org(name=f"{role}-{self.name}", slug=f"{role}-{self.name}")
                db.add(org)
                await db.flush()
                setattr(self, role, org.id)
            await db.commit()

    async def grant(self, kind: str, amount: int, *, rank: int, expired: bool = False,
                    same_age: bool = False) -> None:
        """`rank` decides the block's id, so key order and age order differ, the same on both sides."""
        async with session_maker() as db:
            block = await ledger.grant(db, self.payer, amount_micro=amount, kind=kind, once=False)
            await db.flush()
            block_id = f"{rank:031x}{'0' if self.name == 'old' else '1'}"
            values = {"id": block_id}
            if expired:
                values["expires_at"] = block.created_at - timedelta(days=1)
            if same_age and self.blocks:
                values["created_at"] = (await db.execute(select(CreditBlock.created_at).where(
                    CreditBlock.id == self.blocks[-1]))).scalar_one()
            await db.execute(update(LedgerEntry).where(LedgerEntry.block_id == block.id)
                             .values(block_id=block_id))
            await db.execute(update(CreditBlock).where(CreditBlock.id == block.id).values(**values))
            await db.commit()
        self.blocks.append(block_id)

    async def step(self, op: dict):
        self.monkeypatch.setattr(get_settings(), "money_one_statement", self.one_statement)
        kind, number = op["op"], op.get("call")
        if kind == "reserve":
            async with money_session(session_maker()) as db:
                try:
                    await ledger.reserve(
                        db, self.payer, ENDPOINT, op["micro"], call_id=self.call(number),
                        tags=op["tags"], member_id=op["member"],
                        purchased_only=op["purchased_only"])
                except ledger.InsufficientBalance as refused:
                    return type(refused).__name__, refused.balance_micro, refused.required_micro
                return "reserved"
        if kind == "close":
            use = None if op["key"] is None else (self.payer, op["key"])
            return await close_deferred([DeferredSettle(
                self.call(number), op["billable"], op["actual"], use, op["reason"], dict(op["meta"]),
                payer_org_id=self.payer, reserved_micro=op["reserved"])], charge=op["charge"],
                why=op["why"])
        async with session_maker() as db:
            if kind == "older_hold":
                await db.execute(update(Hold).where(Hold.id == self.call(number)).values(
                    created_at=Hold.created_at - timedelta(days=1)))
            elif kind == "older_day":
                await db.execute(update(Org).where(Org.id == self.payer).values(
                    spent_today_day=Org.spent_today_day - timedelta(days=1)))
            elif kind == "suspend":
                await db.execute(update(Org).where(Org.id == self.payer).values(suspended=op["on"]))
            elif kind == "pay_maker":
                moved = await ledger.settle_to_in_transaction(
                    db, self.call(number), self.maker, actual_micro=op["actual"], meta={"run": number})
                await db.commit()
                return moved
            elif kind == "topup":
                await ledger.topup(db, self.payer, op["micro"], f"{self.name}-pay-{number}")
            elif kind == "refund":
                revoked = await ledger.revoke_in_transaction(
                    db, self.payer, [ledger.RevokeTarget(self.blocks[op["block"]], op["micro"])])
                await db.commit()
                return [tuple(r)[1:] for r in revoked]
            elif kind == "reap":
                await db.execute(update(Hold).where(Hold.id == self.call(number)).values(
                    created_at=Hold.created_at - timedelta(seconds=ledger.hold_ttl_s() + 60)))
                await db.commit()
                return await ledger.reap_stale_holds(db, org_id=self.payer)
            await db.commit()
        return None

    async def picture(self) -> dict:
        """Every money row of the two teams. Ids, team numbers and instants are replaced by what
        they refer to; everything else is compared as stored."""
        teams = {"payer": self.payer, "maker": self.maker}
        rows: dict = {}
        async with session_maker() as db:
            async def read(sql: str):
                found = (await db.execute(text(sql), teams)).all()
                return [tuple(re.sub(r'("pay(?:ee|er)_org_id": )\d+', r"\1team",
                                     str(value).replace(f"{self.name}-", ""))
                              for value in row) for row in found]

            rows["org"] = await read(
                "SELECT balance_micro, spent_today_micro, spent_today_day, suspended FROM org"
                " WHERE id IN (:payer, :maker) ORDER BY id")
            rows["blocks"] = await read(
                "SELECT org_id = :maker, kind, amount_micro, remaining_micro, expires_at IS NULL"
                " FROM creditblock WHERE org_id IN (:payer, :maker) ORDER BY created_at,"
                " kind, amount_micro, remaining_micro")
            rows["holds"] = await read(
                "SELECT id, endpoint_id, amount_micro, purchased_only, allowance FROM hold"
                " WHERE org_id IN (:payer, :maker) ORDER BY id")
            rows["ledger"] = await read(
                "SELECT org_id = :maker, kind, amount_micro, call_id, endpoint_id, block_id IS NULL,"
                " length(id), CAST(meta AS text) FROM ledgerentry WHERE org_id IN (:payer, :maker)"
                " ORDER BY created_at, amount_micro")
            for table in ("tagspend", "memberspend"):
                name = "dim || '=' || val" if table == "tagspend" else "CAST(membership_id AS text)"
                rows[table] = await read(
                    f"SELECT {name}, hold_id, settled, amount_micro, s.created_at ="
                    f" (SELECT l.created_at FROM ledgerentry l WHERE l.call_id = s.hold_id AND"
                    f" l.org_id = s.org_id AND l.kind = 'settle') FROM {table} s"
                    f" WHERE org_id = :payer ORDER BY hold_id, 1")
            rows["archive"] = await read(
                "SELECT key_hash, calls, first_call_at = last_call_at, id FROM archivekeyorg"
                " WHERE org_id = :payer ORDER BY key_hash")
            rows["whole"] = await read(
                "SELECT o.balance_micro = COALESCE((SELECT sum(remaining_micro) FROM creditblock b"
                " WHERE b.org_id = o.id), 0) - COALESCE((SELECT sum(amount_micro) FROM hold h"
                " WHERE h.org_id = o.id), 0) FROM org o WHERE id IN (:payer, :maker)")
        return rows


async def _both(monkeypatch) -> tuple[Side, Side]:
    old, new = Side("old", False, monkeypatch), Side("new", True, monkeypatch)
    await old.open()
    await new.open()
    return old, new


async def _same(old: Side, new: Side, history: list[dict]) -> list:
    answers = []
    for index, op in enumerate(history):
        first, second = await old.step(op), await new.step(op)
        assert first == second, (index, op)
        left, right = await old.picture(), await new.picture()
        for table in left:
            assert left[table] == right[table], (index, op, table)
        answers.append(first)
    return answers


def _reserve(call, micro, *, tags=None, member=None, purchased_only=False) -> dict:
    return {"op": "reserve", "call": call, "micro": micro, "tags": tags or {}, "member": member,
            "purchased_only": purchased_only}


def _close(call, actual=None, *, billable=True, charge=True, key=None, reserved=None, meta=None,
           reason="not_billable_404", why="") -> dict:
    return {"op": "close", "call": call, "actual": actual, "billable": billable, "charge": charge,
            "key": key, "reserved": reserved, "reason": reason, "why": why,
            "meta": {"provider": "provider"} if meta is None else meta}


HOSTILE_META = {
    "percent": "100% %1$s %s %%", "quote": "it's \"quoted\" \\ :call_id", "é\u2028": [1, {"a": None}],
    "consumed_micro": "the caller's own", "float": 0.1, "margin": "mine",
    "%2$s": True}


async def test_every_named_case_leaves_the_same_rows(postgres):
    old, new = await _both(postgres)
    for side in (old, new):
        await side.grant("purchased", 40_000, rank=9)
        await side.grant("promotional", 3_000, rank=7, expired=True)
        await side.grant("bonus", 2_000, rank=2)
        await side.grant("referral", 1_500, rank=5, same_age=True)
        await side.grant("purchased", 60_000, rank=1)
        await side.grant("earned", 1_000, rank=3)
        await side.grant("a_kind_of_tomorrow", 5_000, rank=4)
    tags = {"customer": "a", "workspace": "b"}
    history = [
        _reserve(1, 1_000), _close(1),                                   # at the hold
        _close(1), _close(1, billable=False),                            # closed twice, then released
        _reserve(2, 4_000, tags=tags, member=7), _close(2, 1_500, key="q1"),   # cheaper, some back
        _reserve(3, 3_000, tags=tags, member=7), _close(3, billable=False),    # released
        _close(3, 500, key="q1"),                                        # settle after release
        _reserve(4, 9_000), _close(4, 9_000, key="q1"),                  # across several blocks
        _reserve(5, 2_000, tags=tags), _close(5, 2_600, key="q2", reserved=2_000),   # above the hold
        _reserve(6, 500, tags=tags, member=7), _close(6, 0),             # a zero charge
        _reserve(7, 0, tags=tags), _close(7, 0),                         # nothing held, nothing owed
        _reserve(8, 0), _close(8, 700),                                  # nothing held, a charge
        _reserve(9, 0), _close(9, billable=False),
        _close("never-reserved", 100), _close("never-reserved", billable=False),
        _reserve(10, 1_200, tags=tags), {"op": "older_hold", "call": 10}, _close(10, 700),
        _reserve(11, 800), {"op": "older_hold", "call": 11}, _close(11, billable=False),
        _reserve(12, 900), {"op": "older_hold", "call": 12}, _close(12, 0),
        _reserve(13, 900), {"op": "older_day"}, _close(13, 400),
        _reserve(14, 900), {"op": "older_day"}, _close(14, billable=False, reason="it's 100% \"off\""),
        _reserve(15, 900), _close(15, 300, meta=HOSTILE_META), _reserve(16, 900),
        _close(16, billable=False, meta=HOSTILE_META),
        _reserve(17, 900), _close(17, 900, charge=False, why="routed_call_failed"),
        _reserve(18, 2_500), {"op": "pay_maker", "call": 18, "actual": 2_000},
        _close(18, 100), {"op": "pay_maker", "call": 18, "actual": None},
        _reserve("18:fallback", 600, tags=tags), _close("18:fallback", 450),   # the own-key fallback's child
        {"op": "topup", "call": 1, "micro": 7_000},                      # what an agent payment credits
        _reserve(19, 7_500), _close(19, 7_100),
        _reserve(20, 1_000), {"op": "suspend", "on": True}, _close(20, 800),
        _reserve(21, 1_000), _close(21, billable=False), {"op": "suspend", "on": False},
        _reserve(22, 5_000, purchased_only=True, tags=tags), _close(22, 4_000),
        _reserve(23, 5_000, purchased_only=True), _close(23, billable=False),
        _reserve(24, 1_000), {"op": "reap", "call": 24}, _close(24, 900),
        {"op": "refund", "block": 4, "micro": 10_000},
        _reserve(25, 10_000_000),                                        # refused
        _reserve(26, 1_000), _close(26, 10_000_000, key="q3"),           # more than all the credit
        _reserve(27, 1), _close(27),
        {"op": "topup", "call": 2, "micro": 50_000}, _reserve(28, 100), _close(28, 100),
    ]
    answers = await _same(old, new, history)
    assert answers[1] == 1_000 and answers[2:4] == [0, 0]
    entries = (await new.picture())["ledger"]
    assert sum(row[1] == "settle" for row in entries) >= 18
    assert any('"block_shortfall_micro": 0' not in row[-1] for row in entries if row[1] == "settle")


@pytest.mark.parametrize("seed", range(12))
async def test_made_up_histories_leave_the_same_rows(postgres, seed):
    rng = random.Random(seed)
    if seed % 3 == 0:
        postgres.setattr(get_settings(), "platform_margin", 0.1)
    old, new = await _both(postgres)
    shape = [(rng.choice(KINDS), rng.choice((1, 40, 900, 5_000, 20_000)), rng.random() < .3,
              rng.random() < .3) for _ in range(rng.randint(0, 9))]
    ranks = rng.sample(range(100), len(shape))
    for side in (old, new):
        for (kind, amount, expired, same_age), rank in zip(shape, ranks):
            await side.grant(kind, amount, rank=rank, expired=expired, same_age=same_age)
    history, held = [], {}
    for number in range(45):
        roll = rng.random()
        if roll < .45 or not held:
            held[number] = rng.choice((0, 1, 50, 700, 3_000))
            history.append(_reserve(
                number, held[number], member=rng.choice((None, 7)),
                tags=rng.choice(({}, {"customer": "a"}, {"customer": "b", "workspace": "%s"})),
                purchased_only=rng.random() < .1))
        elif roll < .85:
            call = rng.choice(list(held))
            micro = held[call]
            history.append(_close(
                call, rng.choice((None, 0, micro // 2, micro, micro + 1, micro * 3 + 5)),
                billable=rng.random() < .75, charge=rng.random() < .9,
                key=rng.choice((None, "q1", "q2")), meta=rng.choice((None, {}, HOSTILE_META))))
            if rng.random() < .8:     # the others are closed again later
                del held[call]
        elif roll < .9:
            history.append({"op": "older_hold", "call": rng.choice(list(held))})
        elif roll < .94:
            history.append({"op": "topup", "call": number, "micro": rng.randint(1, 9_000)})
        elif roll < .97:
            history.append({"op": "pay_maker", "call": rng.choice(list(held)),
                            "actual": rng.choice((None, 0, 30))})
        else:
            history.append({"op": "older_day"} if not old.blocks else
                           {"op": "refund", "block": rng.randrange(len(shape)), "micro": 500})
    await _same(old, new, history)


async def _funded(slug: str, *amounts: int) -> int:
    async with session_maker() as db:
        org = Org(name=slug, slug=slug)
        db.add(org)
        await db.flush()
        for amount in amounts or (100_000,):
            await ledger.grant(db, org.id, amount_micro=amount, once=False)
        await db.commit()
        return org.id


async def _held(org_id: int, call_id: str, micro: int = 1_000, **extra) -> str:
    async with session_maker() as db:
        return await ledger.reserve(db, org_id, ENDPOINT, micro, call_id=call_id, **extra)


def _mk(org_id: int, call_id: str, held: int = 1_000) -> MarketplaceCall:
    return MarketplaceCall(
        tool=None, upstream="https://provider.test/resource", consumed=set(), endpoint_id=ENDPOINT,
        provider="provider", tier="platform", cost_type="per_call", estimate_micro=1_000,
        call_id=call_id, payer_org_id=org_id, reserved_micro=held,
        cost_terms={"provider": "provider", "method": "GET"})


async def _closing_entries(call_id: str) -> list[tuple[str, int]]:
    async with session_maker() as db:
        return [tuple(row) for row in (await db.execute(
            select(LedgerEntry.kind, LedgerEntry.amount_micro).where(
                LedgerEntry.call_id == call_id, LedgerEntry.kind != "reserve"))).all()]


@pytest.mark.parametrize("status, kwargs", [
    (200, {}), (404, {}), (None, {"reason": "call_failed_502"}),
    (200, {"observed_override": 400}), (200, {"observed_override": 2_400}),
    (200, {"archive": "k"}), (200, {"archive": "k", "cached_hit": True, "cached_repeat": True}),
    (200, {"overflow_via": "aggregator", "observed_override": 90}),
])
async def test_a_call_that_ends_leaves_the_same_rows(postgres, status, kwargs):
    old, new = await _both(postgres)
    kwargs = dict(kwargs)
    key = kwargs.pop("archive", None)
    answers = []
    for side in (old, new):
        await side.grant("promotional", 100_000, rank=1)
        await side.step(_reserve(1, 1_000, tags={"customer": "a"}, member=3))
        postgres.setattr(get_settings(), "money_one_statement", side.one_statement)
        ended = []
        use = None if key is None else (side.payer, key)
        answers.append((await call_settle._platform_settle(
            _mk(side.payer, side.call(1)), status, archive_use=use,
            finalized=lambda ended=ended: ended.append(1), **kwargs), ended))
    assert answers[0] == answers[1] and answers[0][1] == [1]
    assert await old.picture() == await new.picture()
    assert (await new.picture())["holds"] == []


async def test_a_close_sends_one_statement_and_no_transaction(postgres):
    org_id = await _funded("one-trip")
    await _held(org_id, "settled", tags={"customer": "a"})
    await _held(org_id, "released", tags={"customer": "a"})
    settled, released = _mk(org_id, "settled"), _mk(org_id, "released")
    with statements_seen() as seen:
        assert (await call_settle._platform_settle(settled, 200, archive_use=(org_id, "k")))[0] == 1_000
        assert (await call_settle._platform_settle(released, None))[0] == 0
    assert len(seen) == 2 and all(sql.startswith("with bound") for sql in seen), seen
    postgres.setattr(get_settings(), "money_one_statement", False)
    await _held(org_id, "old-form")
    with statements_seen() as seen:
        await call_settle._platform_settle(_mk(org_id, "old-form"), 200)
    assert len(seen) == 8, seen


async def test_a_wait_for_another_sessions_row_ends_at_the_bound_and_closes_once(postgres):
    """The server ends the wait, whatever this process does; nothing of the statement stays, and
    the second attempt closes the hold."""
    org_id = await _funded("bounded")
    await _held(org_id, "waits")
    postgres.setattr("treg.domain.money.one_statement.LOCK_WAIT_IN_ONE_STATEMENT", "200ms")
    async with session_maker() as holder:
        await holder.execute(select(CreditBlock.id).where(CreditBlock.org_id == org_id).with_for_update())
        with pytest.raises(DBAPIError, match="lock timeout"):
            async with money_session(session_maker(), autocommit=True) as db:
                await ledger.close_hold_alone(db, ledger.HoldClose("waits", True))
        assert await _closing_entries("waits") == []
        closing = asyncio.create_task(call_settle._platform_settle(_mk(org_id, "waits"), 200))
        await asyncio.sleep(0.45)    # its first attempt has ended, its second has not begun
        await holder.rollback()
    assert (await closing)[0] == 1_000
    assert await _closing_entries("waits") == [("settle", -1_000)]
    async with session_maker() as db:     # the bound ended with the statement that set it
        assert (await db.execute(text("SHOW lock_timeout"))).scalar_one() == "0"


async def test_a_close_cancelled_while_it_waits_leaves_the_hold_whole(postgres):
    org_id = await _funded("cancelled")
    await _held(org_id, "cut", tags={"customer": "a"})
    async with session_maker() as holder:
        # The team's row is the last lock: hold and blocks are already changed by the statement.
        await holder.execute(select(Org.id).where(Org.id == org_id).with_for_update(key_share=True))
        closing = asyncio.create_task(call_settle._platform_settle(_mk(org_id, "cut"), 404))
        await asyncio.sleep(0.2)
        assert not closing.done()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        async with asyncio.timeout(5), session_maker() as watcher:
            while (await watcher.execute(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE query LIKE '%WITH bound%'"
                    " AND state = 'active' AND pid <> pg_backend_pid()"
                    " AND datname = current_database()"))).scalar_one():
                await asyncio.sleep(0.02)
        await holder.rollback()
    assert await _closing_entries("cut") == []
    async with session_maker() as db:
        assert (await db.execute(select(Hold.amount_micro).where(Hold.id == "cut"))).scalar_one() == 1_000
        assert await ledger.balance_of(db, org_id) == 99_000
    await call_settle._finish_cancelled_call(None, _mk(org_id, "cut"), "cut")
    assert await _closing_entries("cut") == [("release", 1_000)]


async def test_a_statement_cut_off_at_the_limit_is_closed_once_by_the_ordinary_close(postgres):
    org_id = await _funded("limit")
    await _held(org_id, "slow")
    postgres.setattr(call_settle, "ONE_STATEMENT_LIMIT_S", 0.2)
    async with session_maker() as holder:
        await holder.execute(select(CreditBlock.id).where(CreditBlock.org_id == org_id).with_for_update())
        with statements_seen() as seen:
            closing = asyncio.create_task(call_settle._platform_settle(
                _mk(org_id, "slow"), 200, observed_override=700))
            await asyncio.sleep(0.6)
            assert not closing.done()
            await holder.rollback()
            assert (await closing)[0] == 700
    assert seen[0].startswith("with bound") and any(sql.startswith("delete from hold") for sql in seen)
    assert await _closing_entries("slow") == [("settle", -700)]


def _driver_error(sqlstate: str) -> DBAPIError:
    from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi

    error = AsyncAdapt_asyncpg_dbapi.Error("injected")
    error.sqlstate = sqlstate
    return DBAPIError(None, None, error)


@pytest.mark.parametrize("failure, attempts", [
    (PoolTimeoutError("QueuePool limit reached"), 2),
    (TooManyConnectionsError("remaining connection slots are reserved"), 2),
    (_driver_error("40P01"), 2), (_driver_error("57014"), 2), (_driver_error("55P03"), 2),
    (_driver_error("P0001"), 1), (RuntimeError("database unavailable"), 1),
], ids=["pool", "refused", "deadlock", "cancelled", "lock-timeout", "other", "outage"])
async def test_a_failure_that_left_nothing_is_tried_once_more(postgres, caplog, failure, attempts):
    org_id = await _funded("again")
    await _held(org_id, "again")
    original, sessions = ledger.close_hold_alone, []

    async def fails_once(db, *args, **kwargs):
        sessions.append(db)
        if len(sessions) == 1:
            raise failure
        return await original(db, *args, **kwargs)

    postgres.setattr(ledger, "close_hold_alone", fails_once)
    charged, _ = await call_settle._platform_settle(_mk(org_id, "again"), 200)
    assert len(sessions) == attempts and charged == (1_000 if attempts == 2 else 0)
    assert await _closing_entries("again") == ([("settle", -1_000)] if attempts == 2 else [])
    assert ("settle/release failed" in caplog.text) == (attempts == 1)


async def test_an_answer_lost_after_the_commit_is_not_charged_again(postgres):
    org_id = await _funded("lost")
    await _held(org_id, "lost")
    original = ledger.close_hold_alone

    async def answer_lost(db, *args, **kwargs):
        await original(db, *args, **kwargs)
        raise ConnectionError("the answer is lost")

    postgres.setattr(ledger, "close_hold_alone", answer_lost)
    assert (await call_settle._platform_settle(_mk(org_id, "lost"), 200))[0] == 0
    await call_settle._finish_cancelled_call(None, _mk(org_id, "lost"), "lost")
    assert await _closing_entries("lost") == [("settle", -1_000)]


async def test_a_block_another_close_empties_meanwhile_is_not_drawn_twice(postgres):
    """The statement's snapshot is older than the row it waited for: it must draw from the row."""
    org_id = await _funded("stale", 1_000, 50_000)
    await _held(org_id, "first", 900)
    await _held(org_id, "second", 900)
    async with session_maker() as first:
        await ledger.settle_in_transaction(first, "first")
        second = asyncio.create_task(call_settle._platform_settle(_mk(org_id, "second", 900), 200,
                                                                  observed_override=900))
        await asyncio.sleep(0.3)
        assert not second.done()
        await first.commit()
    assert (await second)[0] == 900
    async with session_maker() as db:
        assert sorted(b.remaining_micro for b in await ledger.blocks_of(db, org_id)) == [0, 49_200]
        assert await ledger.balance_of(db, org_id) == 49_200


@pytest.mark.parametrize("stopped_at, taken, free", [
    ("creditblock", ["hold"], ["org", "tagspend", "memberspend", "archivekeyorg"]),
    ("org", ["hold", "creditblock"], ["tagspend", "memberspend", "archivekeyorg"]),
])
async def test_the_steps_lock_in_the_order_every_other_close_does(postgres, stopped_at, taken, free):
    """Stopped at one row, the statement holds the rows before it and none of the ones after."""
    org_id = await _funded("order")
    for call in ("before", "order"):
        await _held(org_id, call, tags={"customer": "a"}, member_id=3)
    await call_settle._platform_settle(_mk(org_id, "before"), 200, archive_use=(org_id, "k"))
    rows = {"hold": "id = 'order'", "creditblock": f"org_id = {org_id}", "org": f"id = {org_id}",
            "tagspend": "hold_id = 'order'", "memberspend": "hold_id = 'order'",
            "archivekeyorg": f"org_id = {org_id}"}

    async def locked(table: str) -> bool:
        async with session_maker() as db:
            free = (await db.execute(text(
                f"SELECT 1 FROM {table} WHERE {rows[table]} FOR NO KEY UPDATE SKIP LOCKED"))).all()
            return not free

    async with session_maker() as holder:
        await holder.execute(text(f"SELECT 1 FROM {stopped_at} WHERE {rows[stopped_at]} FOR NO KEY UPDATE"))
        closing = asyncio.create_task(call_settle._platform_settle(
            _mk(org_id, "order"), 200, observed_override=300, archive_use=(org_id, "k")))
        await asyncio.sleep(0.3)
        assert [await locked(table) for table in taken] == [True] * len(taken)
        assert [await locked(table) for table in free] == [False] * len(free)
        await holder.rollback()
    assert (await closing)[0] == 300


async def test_an_allowance_hold_is_never_closed_as_a_calls_hold(postgres):
    org_id = await _funded("allowance")
    async with session_maker() as db:
        await allowance.refill_allowance_in_transaction(db, org_id, 5_000)
        await db.commit()
    for settles in (True, False):
        async with money_session(session_maker(), autocommit=True) as db:
            assert await ledger.close_hold_alone(
                db, ledger.HoldClose(allowance.allowance_id(org_id), settles)) is None
    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == 95_000


@pytest.mark.parametrize("outcome", ["yes", "no", "unread"])
async def test_a_charge_above_the_hold_freezes_the_counter_as_before(postgres, outcome):
    org_id = await _funded("overrun")
    await _held(org_id, "over")
    frozen = []

    async def overran(_db, org, charged, reserved):
        assert (org, charged, reserved) == (org_id, 2_400, 1_000)
        assert await _closing_entries("over") == [("settle", -2_400)]
        if outcome == "unread":
            raise RuntimeError("the read failed")
        return outcome == "yes"

    postgres.setattr(allowance_runtime, "overran", overran)
    postgres.setattr(allowance_runtime, "freeze", lambda org: frozen.append(org))
    charged, _ = await call_settle._platform_settle(
        _mk(org_id, "over"), 200, observed_override=2_400)
    assert charged == 2_400
    assert frozen == ([] if outcome == "no" else [org_id])


async def test_money_given_back_clears_the_empty_mark(postgres):
    org_id = await _funded("mark")
    cleared = []

    async def clear(orgs):
        cleared.extend(orgs)

    postgres.setattr(get_settings(), "money_empty_mark_ttl_s", 5)
    postgres.setattr(empty_balance, "clear", clear)
    for call, status, override in (("exact", 200, 1_000), ("less", 200, 400), ("none", None, None)):
        await _held(org_id, call)
        await call_settle._platform_settle(_mk(org_id, call), status, observed_override=override)
        await asyncio.sleep(0)
    assert cleared == [org_id, org_id]


async def test_every_column_without_a_database_default_is_written(postgres):
    """The statement names its columns. One added to these tables later, with a default only the
    models know, must be added to it too."""
    from treg.models import ArchiveKeyOrg

    assert set(LedgerEntry.__table__.columns.keys()) == {
        "id", "org_id", "block_id", "kind", "amount_micro", "call_id", "endpoint_id", "meta",
        "created_at"}
    assert set(ArchiveKeyOrg.__table__.columns.keys()) == {
        "id", "org_id", "key_hash", "first_call_at", "last_call_at", "calls"}


def test_the_format_string_is_the_json_the_ordinary_close_stores():
    from treg.domain.money.one_statement import _Computed, _format_string

    values = (10, 20, 30, 40, 50)
    meta = {**HOSTILE_META, "reserved_micro": _Computed(1), "consumed_micro": _Computed(3),
            "refunded_micro": _Computed(4)}
    filled = _format_string(meta).replace("%%", "\0")
    for number, value in enumerate(values, 1):
        filled = filled.replace(f"%{number}$s", str(value))
    # `%1$s` inside a caller's text was escaped before its `%` could be read as an argument.
    expected = {**HOSTILE_META, "reserved_micro": 10, "consumed_micro": 30, "refunded_micro": 40}
    assert filled.replace("\0", "%") == json.dumps(expected)


async def test_sqlite_keeps_the_ordinary_close():
    if session_maker.kw["bind"].dialect.name != "sqlite":
        pytest.skip("the local-development database")
    assert get_settings().money_one_statement and not call_settle._closes_alone()


def test_the_bound_is_the_one_a_money_transaction_has():
    assert money_session_module.LOCK_WAIT_IN_ONE_STATEMENT == money_session_module.STATEMENT_TIMEOUT
    assert f"{money_session_module.ONE_STATEMENT_LIMIT_S:g}s" == money_session_module.STATEMENT_TIMEOUT
