"""The call path's use of a team's allowance: take, refill, finish, and the ways back to the exact path."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy.exc
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import DBAPIError

from treg.application import allowance_sweep
from treg.application import billing, home, table
from treg.application.hub import runner as hub_runner
from treg.application.call import allowance as runtime
from treg.application.call import reserve as call_reserve
from treg.application.call import settle as call_settle
from treg.application.call.intake import CallMeta, prepare_call_intake
from treg.application.call.resolve import MarketplaceCall
from treg.application.call.types import ReservationFailed
from treg.config import get_settings
from treg.timeutil import utcnow_naive
from treg.domain import money as ledger
from treg.domain.money import allowance
from treg.domain.governance.teams import cascade_delete_org, lock_allowance_holds
from treg.infra import db as infra_db
from treg.infra import empty_balance
from treg.infra import kv, money_session, team_backpressure
from treg.infra.db import reset_db, session_maker
from treg.routers import billing as billing_routes
from treg.domain.identity.access import Caller
from treg.models import (
    ArchiveKeyOrg, CallCharge, Hold, LedgerEntry, Membership, Org, TagBudget, TagSpend, Tool, User,
)

GRANT = 5_000_000
CHUNK = 1_000_000
_AHEAD = runtime._ahead


class FakeStore:
    """The allowance counter and the refill lease, in memory, with the real store's answers."""

    def __init__(self) -> None:
        self.counters: dict[int, dict] = {}
        self.leases: dict[str, str] = {}
        self.lease_until: dict[str, float] = {}
        self.until_ms = 0
        self.lease_answer: str | None = None
        self.run = "run1"
        self.paces = 0
        self.marks: set[str] = set()
        self.renewed: list[str] = []
        self.cleared_batches: list[list[str]] = []
        self.mark_answer = True
        self.texts: dict[str, str] = {}

    async def get_text(self, key):
        return self.texts.get(key)

    async def set_text(self, key, value, ttl_s):
        self.texts[key] = value
        return True

    async def clear_flag(self, key):
        self.texts.pop(key, None)

    async def mark_call_in_flight(self, call_ref, ttl_ms):
        if self.mark_answer:
            self.marks.add(call_ref)
        return self.mark_answer

    async def clear_call_in_flight(self, call_ref):
        self.marks.discard(call_ref)

    async def mark_calls_in_flight(self, call_refs, ttl_ms):
        self.renewed.extend(call_refs)
        self.marks.update(call_refs)

    async def clear_calls_in_flight(self, call_refs):
        self.cleared_batches.append(list(call_refs))
        self.marks.difference_update(call_refs)

    def restart(self) -> None:
        """The store's server starts again: every counter built before is gone."""
        self.run += "x"
        self.counters.clear()

    def expire(self) -> None:
        """Move the clock past the deadline: takes stop until an add sets a later one."""
        self.until_ms = 0

    def _frozen(self, counter) -> bool:
        return counter.get("frozen", 0) != counter.get("thawed", 0)

    async def allowance_take(self, org_id, amount, *, ahead_ms=0, low_micro=0):
        await asyncio.sleep(0)  # a real store call lets other calls run meanwhile
        counter = self.counters.get(org_id)
        now = time.time() * 1000
        if (counter is None or self._frozen(counter) or now > self.until_ms
                or counter.get("avail", 0) < amount):
            return 0
        before = counter["avail"]
        counter["avail"] -= amount
        near = now + ahead_ms > self.until_ms
        if (near or counter["avail"] < low_micro) and (
                now - counter.get("asked", 0) >= 2000
                or (near and counter.get("asked_for") != self.until_ms)
                or before >= low_micro > counter["avail"]):
            counter["asked"], counter["asked_for"] = now, self.until_ms
            return -counter["epoch"]
        return counter["epoch"]

    async def allowance_take_up_to(self, org_id, epoch, amount):
        counter = self.counters.get(org_id)
        if counter is None or counter.get("epoch") != epoch:
            return 0
        taken = min(counter["avail"], amount)
        counter["avail"] -= taken
        if taken:
            counter.pop("filled", None)
        return taken

    async def allowance_give_back(self, org_id, epoch, amount):
        counter = self.counters.get(org_id)
        if counter is None or counter.get("epoch") != epoch:
            return False
        counter["avail"] += amount
        return True

    async def allowance_add(self, org_id, epoch, amount, *, until_ms, ttl_ms, seen_frozen, run):
        if run != self.run:
            return "stale"
        counter = self.counters.get(org_id)
        if counter is not None and counter.get("epoch", 0) > epoch:
            return "stale"
        if counter is None or counter.get("epoch") != epoch:
            counter = self.counters[org_id] = {
                "epoch": epoch, "avail": 0, "frozen": (counter or {}).get("frozen", 0),
                "thawed": (counter or {}).get("thawed", 0)}
        counter["avail"] += amount
        if amount > 0:
            counter.pop("asked", None)
        if counter.setdefault("thawed", 0) < seen_frozen <= counter["frozen"]:
            counter["thawed"] = seen_frozen
        self.until_ms = max(self.until_ms, until_ms)
        counter["filled"] = (counter["avail"], time.time() * 1000)
        return counter["avail"]

    async def allowance_state(self, org_id):
        counter = self.counters.get(org_id, {})
        return (counter.get("avail", 0), counter.get("frozen", 0), counter.get("thawed", 0),
                counter.get("epoch", 0), self.run)

    async def allowance_state_and_pace(self, org_id):
        self.paces += 1
        state = await self.allowance_state(org_id)
        counter = self.counters.get(org_id, {})
        if "filled" not in counter or "epoch" not in counter:
            return (*state, 0, 0)
        filled, at = counter["filled"]
        return (*state, max(0, filled - counter["avail"]), max(0, int(time.time() * 1000 - at)))

    def age_pace(self, org_id: int, seconds: float) -> None:
        """Move the counter's last add `seconds` into the past."""
        filled, at = self.counters[org_id]["filled"]
        self.counters[org_id]["filled"] = (filled, at - seconds * 1000)

    async def allowance_drop(self, org_id, epoch):
        counter = self.counters.get(org_id)
        if counter is None or "avail" not in counter or counter.get("epoch") != epoch:
            return 0
        left, counter["avail"] = counter["avail"], 0
        counter["frozen"] = counter.get("frozen", 0) + 1
        counter.pop("filled", None)
        return left

    async def allowance_freeze(self, org_id, *, ttl_ms=0):
        counter = self.counters.setdefault(org_id, {})
        counter["frozen"] = counter.get("frozen", 0) + 1
        return counter["frozen"]

    async def allowance_retire(self, org_id, epoch, ttl_ms):
        counter = self.counters.get(org_id)
        if counter is not None and counter.get("epoch", 0) > epoch:
            return 0
        left = counter["avail"] if counter is not None and counter.get("epoch") == epoch else 0
        self.counters[org_id] = {"epoch": epoch + 1, "avail": 0,
                                 "frozen": (counter or {}).get("frozen", 0),
                                 "thawed": (counter or {}).get("thawed", 0)}
        return left

    async def acquire_lease(self, key, token, ttl_ms, *, unless=None, owner=None):
        if self.lease_answer is not None:
            return self.lease_answer
        if key in self.leases and self.lease_until.get(key, float("inf")) > time.monotonic():
            return "busy"
        owner = owner or token
        if (self.leases.get(unless, owner) != owner
                and self.lease_until.get(unless, float("inf")) > time.monotonic()):
            return "busy"
        self.leases[key] = token
        self.lease_until[key] = time.monotonic() + ttl_ms / 1000
        return "acquired"

    async def renew_lease(self, key, token, ttl_ms, *, deadline=None):
        if self.leases.get(key) != token or self.lease_until.get(key, 0) <= time.monotonic():
            return "lost"
        self.lease_until[key] = time.monotonic() + ttl_ms / 1000
        return "renewed"

    async def release_lease(self, key, token):
        if self.leases.get(key) == token:
            del self.leases[key]
            self.lease_until.pop(key, None)
        return "released"


@pytest.fixture
async def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(kv, "store", lambda: fake)
    monkeypatch.setattr(kv, "configured", lambda: True)
    monkeypatch.setattr(runtime, "_refused_until", {})
    monkeypatch.setattr(runtime, "_charges", runtime._ChargeWriter())
    monkeypatch.setattr(runtime, "_in_flight", [0])
    monkeypatch.setattr(runtime, "_taking", {})
    monkeypatch.setattr(runtime, "_next_prune_at", 0)
    # The allowance is PostgreSQL only; its logic is still tested on whatever the suite runs on.
    monkeypatch.setattr(runtime, "_database_supported", lambda: True)
    monkeypatch.setattr(runtime, "_freezes_due", {})
    monkeypatch.setattr(runtime, "_freeze_waiters", {})
    monkeypatch.setattr(runtime, "_freeze_tasks", {})
    monkeypatch.setattr(runtime, "_freeze_wake", {})
    monkeypatch.setattr(runtime, "_FREEZE_RETRY_S", 0.001)
    # No refill ahead of the deadline unless a test asks for one: each asserts exact amounts.
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 0, "low_micro": 0})
    monkeypatch.setattr(runtime, "_refreshing", {})
    monkeypatch.setattr(runtime, "_refresh_again", {})
    monkeypatch.setattr(runtime, "_after_refills", set())
    yield fake
    # Folds a settled call left running, and the lease releases they started, belong to this
    # test: the event loop is shared, so they must not write into the next one.
    await _background_done()


@pytest.fixture
async def org_id(monkeypatch):
    await reset_db()
    settings = get_settings()
    monkeypatch.setattr(settings, "platform_margin", 0)
    monkeypatch.setattr(settings, "money_allowance_chunk_micro", CHUNK)
    monkeypatch.setattr(settings, "money_allowance_linger_ms", 1)
    async with session_maker() as db:
        org = Org(id=int(uuid4().hex[:7], 16) + 1, name="allowance", slug=uuid4().hex)
        db.add(org)
        await db.flush()
        await ledger.grant(db, org.id, amount_micro=GRANT)
        await db.commit()
        monkeypatch.setattr(settings, "money_allowance_org_ids", [org.id])
        monkeypatch.setattr(settings, "money_allowance_all_orgs", False)
        monkeypatch.setattr(settings, "money_allowance_excluded_org_ids", [])
        return org.id


@pytest.fixture
def uncovered(monkeypatch):
    """Every overrun counts as one the balance may not cover, for a test of what follows."""
    async def no(db, org_id):
        return False

    monkeypatch.setattr(runtime, "_balance_covers", no)


async def _state(org_id: int) -> tuple[int, int]:
    """(balance, allowance hold amount), with the invariant checked."""
    async with session_maker() as db:
        balance = await ledger.balance_of(db, org_id)
        blocks = sum(b.remaining_micro for b in await ledger.blocks_of(db, org_id))
        holds = await ledger.open_holds_of(db, org_id)
    assert balance == blocks - sum(h.amount_micro for h in holds)
    return balance, sum(h.amount_micro for h in holds if h.allowance)


async def _queued(org_id: int) -> int:
    async with session_maker() as db:
        return len((await db.execute(
            select(CallCharge.call_id).where(CallCharge.org_id == org_id))).all())


async def _finish(org_id, call_id, epoch, reserved, **kwargs) -> int:
    return await runtime.finish(org_id, call_id, epoch, reserved, endpoint_id="e.metered", **kwargs)


async def _lease_releases_done() -> None:
    loop = asyncio.get_running_loop()
    await asyncio.gather(*(task for task in runtime._lease_releases if task.get_loop() is loop))


async def _background_done() -> None:
    """The folds calls left running, then the lease releases they started."""
    loop = asyncio.get_running_loop()
    await asyncio.gather(*(task for task in runtime._background_folds if task.get_loop() is loop))
    await _lease_releases_done()


async def _fold(org_id: int) -> allowance.Folded:
    async with session_maker() as db:
        folded = await allowance.fold_charges_in_transaction(db, org_id)
        await db.commit()
    return folded


async def test_the_first_take_opens_the_allowance_and_later_ones_touch_no_balance(org_id, store):
    assert runtime.enabled_for(org_id) and not runtime.enabled_for(org_id + 1)
    epoch = await runtime.take(org_id, 600)
    assert epoch and store.counters[org_id]["avail"] == CHUNK - 600
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)
    assert await runtime.take(org_id, 600) == epoch
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)


async def test_finishing_a_call_charges_what_it_cost_and_gives_back_the_rest(org_id, store):
    epoch = await runtime.take(org_id, 600)
    assert await _finish(org_id, "call-1", epoch, 600, billable=True, actual_micro=450,
                         meta={"provider": "p"}) == 450
    assert store.counters[org_id]["avail"] == CHUNK - 450
    async with session_maker() as db:
        row = (await db.execute(select(CallCharge))).scalar_one()
    assert (row.call_id, row.amount_micro, row.meta["provider"]) == ("call-1", 450, "p")
    assert (await _fold(org_id)).consumed_micro == 450
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK - 450)


async def test_a_call_that_is_not_billable_gives_everything_back_and_writes_nothing(org_id, store):
    epoch = await runtime.take(org_id, 600)
    assert await _finish(org_id, "call-1", epoch, 600, billable=False) == 0
    assert store.counters[org_id]["avail"] == CHUNK
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge))).first() is None


async def _occupy_the_rest_of_the_balance(org_id: int) -> None:
    """Leave the team nothing but its allowance, as when other holds have the rest."""
    async with session_maker() as db:
        await ledger.reserve(db, org_id, "e.other", await ledger.balance_of(db, org_id),
                             call_id="other-hold")


async def test_an_overrun_is_owed_by_the_balance_and_stops_the_counter_until_a_refill_looks(
        org_id, store, monkeypatch):
    """Two calls set aside 600 and 400 of a 1_000 hold; the team has nothing else. The first
    costs 1_500. When the second is cancelled, its 400 must not be offered to a new call: the
    team is 500 overdrawn."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", 1_000)
    first = await runtime.take(org_id, 600)
    second = await runtime.take(org_id, 400)
    await _occupy_the_rest_of_the_balance(org_id)
    assert await _finish(org_id, "first", first, 600, billable=True, actual_micro=1_500) == 1_500
    assert await _state(org_id) == (-900, 400), "the hold still has what the second set aside"
    assert await _finish(org_id, "second", second, 400, billable=False) == 0
    assert store.counters[org_id]["avail"] == 400
    assert await runtime.take(org_id, 400) is None, "frozen: only a refill may reopen it"
    assert store.counters[org_id]["avail"] == 0
    assert await _state(org_id) == (-500, 0), "what was left went back; the exact path decides"


async def test_an_overrun_the_balance_covers_leaves_the_counter_open_and_answers_from_its_fold(
        org_id, store):
    epoch = await runtime.take(org_id, 600)
    assert await _finish(org_id, "call-1", epoch, 600, billable=True, actual_micro=900) == 900
    assert await _queued(org_id) == 0, "the call was answered with what its fold took"
    assert store.counters[org_id].get("frozen", 0) == 0
    assert await runtime.take(org_id, 600) == epoch
    assert runtime.refills(org_id) == 1, "no refill was needed to go on"
    assert await _state(org_id) == (GRANT - CHUNK - 300, CHUNK - 600), "the balance paid the overrun"


async def test_an_overrun_is_answered_with_what_its_fold_took_when_another_draw_came_first(
        org_id, store, monkeypatch):
    """A's overrun is covered when written; B, on a hold of its own, then takes more than its
    hold before A's fold. A is told what the ledger took for it, never more."""
    caller = await _caller(org_id)
    mk = _call(org_id, estimate=2_000_000)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "b")
    epoch = await runtime.take(org_id, 500_000)
    fold = runtime._settled

    async def b_settles_first(org, call_id, amount, **kwargs):
        assert await call_settle._platform_settle(mk, 200, observed_override=4_000_000) == (
            4_000_000, 4_000_000)
        return await fold(org, call_id, amount, **kwargs)

    monkeypatch.setattr(runtime, "_settled", b_settles_first)
    answered = await _finish(org_id, "a", epoch, 500_000, billable=True, actual_micro=1_500_000)
    async with session_maker() as db:
        settled = {e.call_id: -e.amount_micro for e in await ledger.entries_of(db, org_id)
                   if e.kind == "settle"}
    assert settled == {"a": answered, "b": 4_000_000} and answered == 1_000_000


async def test_every_call_overrunning_spends_the_balance_to_the_cushion_and_no_further(
        org_id, store):
    """Each call costs three times what it set aside. The counter stays open while the balance
    has a chunk beyond all it owes, and stops at the first overrun that leaves it less."""
    admitted = 0
    while store.counters.get(org_id, {}).get("frozen", 0) == 0:
        epoch = await runtime.take(org_id, 100_000)
        assert epoch is not None
        assert await _finish(org_id, f"call-{admitted}", epoch, 100_000, billable=True,
                             actual_micro=300_000) == 300_000
        admitted += 1
    async with session_maker() as db:
        free = await allowance.unheld_free(db, org_id)
    assert admitted > 3 and 0 <= free < CHUNK


async def test_an_overrun_of_a_team_with_a_daily_cap_stops_the_counter(org_id, store):
    """Far inside the cap: an exact reserve still open beside the writer's read would count
    toward the day, and only a refill reads the day again."""
    epoch = await runtime.take(org_id, 600)
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=GRANT * 10))
        await db.commit()
    assert await _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900) == 900
    assert store.counters[org_id]["frozen"] == 1


async def test_settlements_outside_the_allowance_stop_the_counter_only_when_uncovered(
        org_id, store):
    caller = await _caller(org_id)
    await runtime.take(org_id, 100)
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "covered")
    assert await call_settle._platform_settle(mk, 200, observed_override=900) == (900, 900)
    assert store.counters[org_id].get("frozen", 0) == 0
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "uncovered")
    await _occupy_the_rest_of_the_balance(org_id)
    assert await call_settle._platform_settle(mk, 200, observed_override=900) == (900, 900)
    assert store.counters[org_id]["frozen"] == 1


async def test_an_overrun_another_writer_hid_is_read_again_once_committed(
        org_id, store, monkeypatch):
    """Two writers commit overruns side by side, each reading the balance before the other's.
    The one that reads again after its commit sees both, and stops the counter."""
    epoch = await runtime.take(org_id, 600)
    await _occupy_the_rest_of_the_balance(org_id)
    covers, asked = allowance.balance_covers_queue, []

    async def before_the_other_committed(db, org, **kwargs):
        asked.append(org)
        return len(asked) == 1 or await covers(db, org, **kwargs)

    monkeypatch.setattr(allowance, "balance_covers_queue", before_the_other_committed)
    assert await _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900) == 900
    assert len(asked) >= 2 and store.counters[org_id]["frozen"] >= 1


async def _postgres_only() -> None:
    async with session_maker() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("row locks: PostgreSQL only")


async def _overrun_beside(org_id, monkeypatch, stage_debit, commit_debit) -> int:
    """A takes 0.5M and costs 2M. `stage_debit` draws on the blocks and has not committed when
    A's charge is written; `commit_debit` commits it as A starts folding. Returns A's answer."""
    epoch = await runtime.take(org_id, 500_000)
    await stage_debit()
    fold = runtime._settled

    async def debit_commits_first(org, call_id, amount, **kwargs):
        await commit_debit()
        return await fold(org, call_id, amount, **kwargs)

    monkeypatch.setattr(runtime, "_settled", debit_commits_first)
    return await _finish(org_id, "a", epoch, 500_000, billable=True, actual_micro=2_000_000)


async def test_a_fold_that_leaves_the_counter_unbacked_after_a_settlement_stops_it(
        org_id, store, monkeypatch):
    """B settles 3M on a 1M hold and has not committed when A's overrun is written, so the
    writer judges it covered. A's fold sees B, and the counter admits no more calls."""
    await _postgres_only()
    caller = await _caller(org_id)
    mk = _call(org_id, estimate=1_000_000)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "b")
    checked, release = asyncio.Event(), asyncio.Event()
    overran = runtime.overran

    async def pauses_before_commit(*args):
        stopped = await overran(*args)
        checked.set()
        await release.wait()
        return stopped

    monkeypatch.setattr(runtime, "overran", pauses_before_commit)
    settling = []

    async def stage():
        settling.append(asyncio.create_task(
            call_settle._platform_settle(mk, 200, observed_override=3_000_000)))
        await checked.wait()

    async def commit():
        release.set()
        await settling[0]

    assert await _overrun_beside(org_id, monkeypatch, stage, commit) == 2_000_000
    await _background_done()
    assert await runtime.take(org_id, 200_000) is None


async def test_the_counter_is_stopped_before_the_fold_gives_its_lease_back(
        org_id, store, monkeypatch):
    """As above, with the store slow to take the fold's lease back: A is answered first, and a
    call admitted after that answer already finds the counter stopped."""
    await _postgres_only()
    caller = await _caller(org_id)
    mk = _call(org_id, estimate=1_000_000)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "b")
    released, slow = asyncio.Event(), []
    give_back = runtime._release_lease_soon

    def slow_release(store_, key, token):
        if not slow:
            return give_back(store_, key, token)

        async def later():
            await released.wait()
            await store_.release_lease(key, token)
        task = asyncio.ensure_future(later())
        runtime._lease_releases.add(task)
        task.add_done_callback(runtime._lease_releases.discard)
        return task

    monkeypatch.setattr(runtime, "_release_lease_soon", slow_release)
    checked, release = asyncio.Event(), asyncio.Event()
    overran = runtime.overran

    async def pauses_before_commit(*args):
        stopped = await overran(*args)
        checked.set()
        await release.wait()
        return stopped

    monkeypatch.setattr(runtime, "overran", pauses_before_commit)
    settling = []

    async def stage():
        settling.append(asyncio.create_task(
            call_settle._platform_settle(mk, 200, observed_override=3_000_000)))
        await checked.wait()

    async def commit():
        release.set()
        await settling[0]
        slow.append(True)

    try:
        assert await _overrun_beside(org_id, monkeypatch, stage, commit) == 2_000_000
        assert not released.is_set() and runtime._lease_releases, "the lease is still held"
        assert await runtime.take(org_id, 200_000) is None
    finally:
        released.set()
        await _background_done()


@pytest.mark.parametrize("read", ["empty fold", "direct read"])
async def test_an_overrun_another_process_folded_stops_the_counter_before_it_is_answered(
        org_id, store, monkeypatch, read):
    """A refund and A's overrun leave the team short, and another process folds A: its freeze
    lives in that process until the store takes it. A, answered here from the entry that fold
    wrote (found by a fold of its own that applies nothing, or read while the other process
    holds the lease), stops the counter before the next call can be admitted."""
    await _postgres_only()
    epoch = await runtime.take(org_id, 500_000)
    async with session_maker() as db:
        block, = await ledger.blocks_of(db, org_id)
        await ledger.revoke_in_transaction(db, org_id, [ledger.RevokeTarget(block.id, 4_000_000)])
        await db.commit()
    async with session_maker() as db:
        await allowance.record_charges(db, [allowance.Charge(
            "a", org_id, "e.metered", actual_micro=2_000_000, reserved_micro=500_000,
            epoch=epoch)])
        await db.commit()
    assert (await _fold(org_id)).overran, "folded elsewhere, with no freeze sent from here"
    assert store.counters[org_id].get("frozen", 0) == 0
    if read == "direct read":
        store.lease_answer = "busy"
    assert await runtime._settled(org_id, "a", 2_000_000, overrun=True) == 1_000_000
    assert await runtime.take(org_id, 200_000) is None


async def test_an_overrun_whose_cover_cannot_be_read_in_time_stops_the_counter_after(
        org_id, store, monkeypatch):
    """No entry is found before the deadline and the pool has no connection left for the cover:
    the call still answers within its deadline, and the cover is read once the pool frees."""
    monkeypatch.setattr(runtime, "_BACKLOG_FOLD", 2)
    monkeypatch.setattr(runtime, "_cover_reads", {})
    store.lease_answer = "busy"
    lookup, sessions, free = runtime._settled_entry, runtime.session_maker, asyncio.Event()

    class FullPool:
        async def __aenter__(self):
            await free.wait()
            self.db = sessions()
            return await self.db.__aenter__()

        async def __aexit__(self, *exc):
            return await self.db.__aexit__(*exc)

    async def then_the_pool_fills(*args):
        settled = await lookup(*args)
        monkeypatch.setattr(runtime, "session_maker", FullPool)
        return settled

    monkeypatch.setattr(runtime, "_settled_entry", then_the_pool_fills)
    async with session_maker() as db:
        block, = await ledger.blocks_of(db, org_id)
        await ledger.revoke_in_transaction(db, org_id, [ledger.RevokeTarget(block.id, GRANT)])
        await db.commit()
    started = time.monotonic()
    assert await runtime._settled(org_id, "not-written", 2_000_000, overrun=True) == 2_000_000
    assert time.monotonic() - started < runtime._SETTLED_WAIT_S + 0.2
    reading, = runtime._cover_reads.values()
    assert store.counters.get(org_id, {}).get("frozen", 0) == 0, "not stopped before it is read"
    free.set()
    await reading
    assert store.counters[org_id]["frozen"] == 1


async def test_an_entry_committed_while_the_cover_is_read_is_the_answer(
        org_id, store, monkeypatch):
    """The lookup gives up and answers the charge; the call's own fold commits its entry while
    the cover is read. The call answers with what that entry took."""
    lists = []

    async def gives_up(org, call_id, amount, found, overrun, end):
        lists.append(found)
        return amount

    async def fold_commits_meanwhile(org, deadline):
        lists[0].append(1_000_000)

    monkeypatch.setattr(runtime, "_settled_entry", gives_up)
    monkeypatch.setattr(runtime, "_stop_if_unbacked", fold_commits_meanwhile)
    assert await runtime._settled(org_id, "a", 2_000_000, overrun=True) == 1_000_000


async def test_a_fold_that_leaves_the_counter_unbacked_after_a_refund_stops_it(
        org_id, store, monkeypatch):
    """A refund revokes 4M and has not committed when A's overrun is written. A's fold takes
    what is left, and the counter admits no more calls."""
    await _postgres_only()
    refund = []

    async def stage():
        db = session_maker()
        block, = await ledger.blocks_of(db, org_id)
        await ledger.revoke_in_transaction(db, org_id, [ledger.RevokeTarget(block.id, 4_000_000)])
        refund.append(db)

    async def commit():
        await refund[0].commit()
        await refund[0].close()

    assert await _overrun_beside(org_id, monkeypatch, stage, commit) == 1_000_000
    await _background_done()
    assert await runtime.take(org_id, 200_000) is None


async def test_a_call_written_with_an_overrun_is_answered_from_the_fold(
        org_id, store, monkeypatch):
    """A sets aside what it costs; B, in the same write, costs more. Another writer's charge may
    be folded before either, so both answer with what the ledger took."""
    folded = []
    fold = runtime._settled

    async def records(org, call_id, amount, **kwargs):
        folded.append(call_id)
        return await fold(org, call_id, amount, **kwargs)

    monkeypatch.setattr(runtime, "_settled", records)
    epoch = await runtime.take(org_id, 1_000)
    answers = await asyncio.gather(
        _finish(org_id, "a", epoch, 500, billable=True, actual_micro=500),
        _finish(org_id, "b", epoch, 500, billable=True, actual_micro=900))
    assert answers == [500, 900] and sorted(folded) == ["a", "b"]


async def test_a_refund_leaves_a_queued_charge_the_credit_it_was_answered_with(org_id, store):
    """The refund runs while the 1M overrun is still queued, not folded: only what the queue
    does not owe is revoked."""
    epoch = await runtime.take(org_id, 500_000)
    async with session_maker() as db:
        await allowance.record_charges(db, [allowance.Charge(
            "a", org_id, "e.metered", actual_micro=1_500_000, reserved_micro=500_000,
            epoch=epoch)])
        await db.commit()
        queued = (await db.execute(select(CallCharge.call_id, CallCharge.overrun_micro).where(
            CallCharge.org_id == org_id))).all()
    assert queued == [("a", 1_000_000)], "the overrun is still queued"
    async with session_maker() as db:
        block, = await ledger.blocks_of(db, org_id)
        revoked, = await ledger.revoke_in_transaction(
            db, org_id, [ledger.RevokeTarget(block.id, 4_000_000)])
        await db.commit()
    assert revoked.revoked_micro == 3_000_000, "the queue owes 1_000_000 of the 4_000_000"
    await _fold(org_id)
    async with session_maker() as db:
        settled = [e.amount_micro for e in await ledger.entries_of(db, org_id)
                   if e.kind == "settle"]
    assert settled == [-1_500_000]
    assert await _state(org_id) == (0, 500_000)


async def test_a_call_is_told_what_its_teams_credit_really_paid(org_id, store, monkeypatch):
    """All the team has is set aside; the call costs twice that. The ledger can take only what
    there is and records the rest as a shortfall, and the call is told the same figure."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    epoch = await runtime.take(org_id, GRANT)
    assert await _finish(org_id, "call-1", epoch, GRANT, billable=True,
                         actual_micro=2 * GRANT) == GRANT
    async with session_maker() as db:
        entry, = [e for e in await ledger.entries_of(db, org_id) if e.kind == "settle"]
    assert entry.amount_micro == -GRANT and entry.meta["block_shortfall_micro"] == GRANT


async def test_a_counter_left_above_its_hold_is_brought_back_down_by_the_next_refill(
        org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", 1_000)
    epoch = await runtime.take(org_id, 100)
    store.counters[org_id]["avail"] += 5_000  # as if a give-back was applied twice
    store.expire()
    assert await runtime.take(org_id, 100) == epoch
    balance, hold = await _state(org_id)
    assert store.counters[org_id]["avail"] == hold - 100


async def test_calls_finishing_together_share_one_insert(org_id, store, monkeypatch):
    writes = []
    write = runtime._ChargeWriter._write

    async def counted(batch, **kwargs):
        writes.append(len(batch))
        return await write(batch, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(counted))
    epochs = [await runtime.take(org_id, 100) for _ in range(40)]
    charged = await asyncio.gather(*(
        _finish(org_id, f"call-{index}", epoch, 100, billable=True, actual_micro=70)
        for index, epoch in enumerate(epochs)))
    assert charged == [70] * 40 and writes == [40]
    assert (await _fold(org_id)).calls == 40


async def _instantly(monkeypatch) -> None:
    real_sleep = asyncio.sleep

    async def soon(delay):
        await real_sleep(0)

    monkeypatch.setattr(runtime.asyncio, "sleep", soon)


async def test_a_write_that_committed_but_reported_failure_is_charged_and_not_given_back(
        org_id, store, monkeypatch):
    """The first attempt commits and its answer is lost; the retry finds the database down.
    Two errors do not mean nothing was written."""
    write, attempts = runtime._ChargeWriter._write, []

    async def lossy(rows, **kwargs):
        attempts.append(len(rows))
        if len(attempts) == 1:
            await write(rows)
        if len(attempts) <= 2:
            raise ConnectionError("lost")
        return await write(rows, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(lossy))
    epoch = await runtime.take(org_id, 600)
    await _instantly(monkeypatch)
    assert await _finish(org_id, "call-1", epoch, 600, billable=True) == 600
    assert store.counters[org_id]["avail"] == CHUNK - 600, "what was charged is not offered again"
    await runtime._charges._retry_task
    assert runtime._charges._unconfirmed == [] and len(attempts) == 3
    assert (await _fold(org_id)) == allowance.Folded(calls=1, charged_micro=600, consumed_micro=600)
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK - 600)


async def test_a_charge_the_database_refused_is_written_once_the_database_is_back(
        org_id, store, monkeypatch):
    write, database_up = runtime._ChargeWriter._write, asyncio.Event()

    async def down_until_back(rows, **kwargs):
        if not database_up.is_set():
            raise ConnectionError("database down")
        return await write(rows, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(down_until_back))
    epoch = await runtime.take(org_id, 600)
    await _instantly(monkeypatch)
    assert await _finish(org_id, "call-1", epoch, 600, billable=True, actual_micro=450) == 450
    assert store.counters[org_id]["avail"] == CHUNK - 450
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge))).first() is None
    database_up.set()
    await runtime._charges._retry_task
    assert (await _fold(org_id)).consumed_micro == 450


async def test_a_marked_calls_mark_outlives_its_unconfirmed_charge_until_it_is_written(
        org_id, store, monkeypatch):
    """The call is answered while its charge is unconfirmed; a stale claim could then read
    neither the mark nor the charge. The writer keeps the mark, renewing it, until it lands."""
    write, attempts = runtime._ChargeWriter._write, []

    async def down_then_up(rows, **kwargs):
        attempts.append(len(rows))
        if len(attempts) <= 3:
            raise ConnectionError("database down")
        return await write(rows, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(down_then_up))
    epoch = await runtime.take(org_id, 600)
    store.marks.add("keyed-1")
    await _instantly(monkeypatch)
    assert await _finish(org_id, "keyed-1", epoch, 600, billable=True, actual_micro=450,
                         marked=True) == 450
    assert store.marks == {"keyed-1"}, "answered, charge unconfirmed: the mark stays"
    await runtime._charges._retry_task
    assert "keyed-1" in store.renewed and store.marks == set()
    assert await _queued(org_id) == 1


async def test_the_writer_renews_a_mark_while_its_charge_is_still_queued(
        org_id, store, monkeypatch):
    """Handed over but not yet written, not even tried: the request may be gone, so the writer
    renews the mark on its own clock, not only once a write has failed."""
    monkeypatch.setattr(runtime, "_MARK_RENEW_S", 0.01)
    monkeypatch.setattr(get_settings(), "money_allowance_linger_ms", 300)
    epoch = await runtime.take(org_id, 600)
    store.marks.add("keyed-1")
    finishing = asyncio.create_task(_finish(
        org_id, "keyed-1", epoch, 600, billable=True, actual_micro=450, marked=True))
    await asyncio.sleep(0.1)
    assert await _queued(org_id) == 0 and "keyed-1" in store.renewed
    assert await finishing == 450
    assert store.marks == set() and await _queued(org_id) == 1


async def test_the_writer_sets_again_a_mark_the_store_lost_while_its_charge_is_unwritten(
        org_id, store, monkeypatch):
    """The store restarted and lost the mark; the writer still holds the unwritten charge, so its
    next renewal puts the mark back."""
    monkeypatch.setattr(runtime, "_MARK_RENEW_S", 0.01)
    monkeypatch.setattr(get_settings(), "money_allowance_linger_ms", 300)
    epoch = await runtime.take(org_id, 600)
    store.marks.add("keyed-1")
    finishing = asyncio.create_task(_finish(
        org_id, "keyed-1", epoch, 600, billable=True, actual_micro=450, marked=True))
    await asyncio.sleep(0.02)
    store.marks.clear()  # the store restarted
    await asyncio.sleep(0.05)
    assert store.marks == {"keyed-1"} and await _queued(org_id) == 0
    assert await finishing == 450
    assert store.marks == set() and await _queued(org_id) == 1


async def test_a_marked_call_charged_nothing_clears_its_mark(org_id, store):
    epoch = await runtime.take(org_id, 600)
    store.marks.add("keyed-1")
    assert await _finish(org_id, "keyed-1", epoch, 600, billable=False, marked=True) == 0
    assert store.marks == set()


async def test_no_call_is_admitted_while_charges_wait_to_be_written(org_id, store, monkeypatch):
    """With the database refusing writes, each admitted call would add a charge to a bounded
    retry queue. So none is admitted until the queue is written."""
    write, down = runtime._ChargeWriter._write, [True]

    async def maybe(rows, **kwargs):
        if down[0]:
            raise ConnectionError("database down")
        return await write(rows, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(maybe))
    first, second = await runtime.take(org_id, 100), await runtime.take(org_id, 100)
    real_sleep = asyncio.sleep

    async def retry_waits(delay):
        await real_sleep(0 if delay < 1 else 0.02)

    monkeypatch.setattr(runtime.asyncio, "sleep", retry_waits)
    assert await _finish(org_id, "a", first, 100, billable=True) == 100
    assert await runtime.take(org_id, 100) is None, "this process is behind on its charges"
    assert await _finish(org_id, "b", second, 100, billable=True) == 100
    down[0] = False
    await runtime._charges._retry_task
    assert await _queued(org_id) == 2, "both charges landed once the database was back"
    assert await runtime.take(org_id, 100) == first


async def test_a_retried_batch_marks_only_the_paid_questions_its_rows_are_new_for(
        org_id, store, monkeypatch):
    """One charge of the batch was committed by the lost first attempt, the other was not. The
    rewrite must still mark the second's question as paid."""
    marked = []

    async def note(db, uses):
        marked.extend(uses)

    monkeypatch.setattr(runtime.archive, "note_org_uses_in_transaction", note)
    async with session_maker() as db:
        await allowance.record_charges(db, [allowance.Charge("a", org_id, "e", 100)])
        await db.commit()
    await runtime._ChargeWriter._write([
        (allowance.Charge("a", org_id, "e", 100), (org_id, "question-a")),
        (allowance.Charge("b", org_id, "e", 100), (org_id, "question-b")),
    ])
    assert marked == [(org_id, "question-b")] and await _queued(org_id) == 2


async def test_takes_racing_an_empty_counter_refill_it_once(org_id, store):
    epochs = await asyncio.gather(*(runtime.take(org_id, 1_000) for _ in range(30)))
    assert len(set(epochs)) == 1 and epochs[0]
    assert store.counters[org_id]["avail"] == CHUNK - 30_000
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)


async def test_a_refill_tops_the_counter_back_up_and_leaves_the_queue_to_the_background_loop(
        org_id, store):
    """Calls wait on a refill, so it does not apply queued charges. Their money stays in the
    hold until the loop applies them."""
    epoch = await runtime.take(org_id, CHUNK)
    await _finish(org_id, "call-1", epoch, CHUNK, billable=True, actual_micro=CHUNK - 100)
    assert store.counters[org_id]["avail"] == 100
    assert await runtime.take(org_id, 500) == epoch
    assert store.counters[org_id]["avail"] == CHUNK - 500
    assert await _queued(org_id) == 1
    assert await _state(org_id) == (GRANT - 2 * CHUNK + 100, 2 * CHUNK - 100)
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await _queued(org_id) == 0
    assert await _state(org_id) == (GRANT - 2 * CHUNK + 100, CHUNK)


@pytest.mark.parametrize("left", [CHUNK, 600, 0])
async def test_a_counter_left_by_a_closed_hold_does_not_count_toward_the_next_one(
        org_id, store, left):
    """The sweep closed the hold and the store did not take the counter's retiring. Whatever
    the counter still shows belongs to no hold: the next hold is opened for a whole chunk, and
    its counter replaces the old one."""
    epoch = await runtime.take(org_id, CHUNK)
    await store.allowance_give_back(org_id, epoch, left)
    async with session_maker() as db:
        await allowance.close_allowance_in_transaction(db, org_id, reason="idle")
        await db.commit()
    store.expire()
    assert store.counters[org_id]["avail"] == left
    rebuilt = await runtime.take(org_id, 500)
    assert rebuilt and rebuilt > epoch
    assert store.counters[org_id]["avail"] == CHUNK - 500
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)


async def test_a_drain_that_arrives_late_takes_nothing_from_a_later_hold(org_id, store, monkeypatch):
    """A drain empties the counter, then stalls. The hold is closed and another opened, with a
    call admitted against it. What the old counter held is not the new hold's to return."""
    old = await runtime.take(org_id, 100)
    await runtime.finish(org_id, "first", old, 100, endpoint_id="e", billable=False)
    drop = store.allowance_drop

    async def stalls_after(org, epoch):
        left = await drop(org, epoch)
        monkeypatch.setattr(store, "allowance_drop", drop)
        async with session_maker() as db:
            await allowance.close_allowance_in_transaction(db, org_id, reason="idle")
            await db.commit()
        await store.allowance_retire(org, epoch, 60_000)
        assert await runtime.take(org_id, 700), "a later hold, with a call in flight"
        return left

    monkeypatch.setattr(store, "allowance_drop", stalls_after)
    await runtime._drain(org_id, old, "late")
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK), "the later hold is whole"
    assert store.counters[org_id]["avail"] == CHUNK - 700
    await runtime._drain(org_id, old, "late again")
    assert store.counters[org_id]["avail"] == CHUNK - 700, "nor is the later counter emptied"


async def test_a_charge_its_hold_no_longer_backs_stops_the_counter_like_an_overrun(
        org_id, store, monkeypatch):
    """A call set 600 aside from a hold that was closed before its charge was written. The
    charge is within what it set aside, and all of it comes out of the balance, which has
    nothing. The 300 the later hold's counter still offers must not be handed out."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", 1_000)
    old = await runtime.take(org_id, 600)
    async with session_maker() as db:
        await allowance.close_allowance_in_transaction(db, org_id, reason="idle")
        await db.commit()
    await store.allowance_retire(org_id, old, 60_000)
    later = await runtime.take(org_id, 700)
    assert later and later != old
    await _occupy_the_rest_of_the_balance(org_id)
    assert await _state(org_id) == (0, 1_000) and store.counters[org_id]["avail"] == 300
    assert await _finish(org_id, "late", old, 600, billable=True, actual_micro=600) == 600
    counter = store.counters[org_id]
    assert counter["frozen"] != counter["thawed"], "frozen though nothing overran"
    assert await runtime.take(org_id, 100) is None, "a refill read the balance: it is below zero"
    assert store.counters[org_id]["avail"] == 0
    assert await _state(org_id) == (-300, 700), "the later hold keeps what its call set aside"


async def _statements(run) -> list[str]:
    seen: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        seen.append(" ".join(statement.lower().split()))

    engine = infra_db._engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        await run()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return seen


async def test_the_charge_writer_decides_a_charges_hold_inside_a_real_transaction(org_id, store):
    """PostgreSQL: the hold guard held shared, a plain read of the hold, then the insert. SQLite
    has no advisory locks and begins its transaction at the first write, so there the insert
    comes first and the hold is read under the lock it took."""
    epoch = await runtime.take(org_id, 600)
    charge = allowance.Charge("ordered", org_id, "e.metered", 400, None, 600, epoch)
    seen = await _statements(lambda: runtime._ChargeWriter._write([(charge, None)]))
    insert = next(i for i, text in enumerate(seen) if text.startswith("insert into callcharge"))
    hold = next(i for i, text in enumerate(seen) if " from hold " in text)
    if infra_db._is_sqlite:
        assert insert < hold
    else:
        guard = next(i for i, text in enumerate(seen) if "pg_advisory_xact_lock_shared" in text)
        assert guard < hold < insert and " for " not in seen[hold]
        assert any("idle_in_transaction_session_timeout" in text for text in seen[:guard])


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_fold_and_a_refill_do_not_wait_for_a_charge_write_in_progress(org_id, store):
    """PostgreSQL lets a later sharer pass a waiting exclusive lock, so under a steady stream of
    charge writes a fold asking for the full row lock would wait for a gap between them."""
    epoch = await runtime.take(org_id, 600)
    await _finish(org_id, "queued", epoch, 600, billable=True, actual_micro=400)
    store.expire()
    async with session_maker() as writer:
        assert await allowance.holds_behind(writer, [org_id]) == {org_id: epoch}
        async with session_maker() as db:
            folded = await asyncio.wait_for(allowance.fold_charges_in_transaction(db, org_id), 5)
            await db.commit()
        assert folded.calls == 1
        assert await asyncio.wait_for(runtime.take(org_id, 100), 5), "the refill went through"


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_close_that_deletes_the_hold_waits_for_a_charge_write_in_progress(org_id, store):
    """The write found the charge's own hold: the hold is still there when the write commits,
    and the close applies the charge to it."""
    epoch = await runtime.take(org_id, 600)
    before, held = await _state(org_id)
    charge = allowance.Charge("in-flight", org_id, "e.metered", None, None, 600, epoch)
    async with session_maker() as writer:
        assert await allowance.holds_behind(writer, [org_id]) == {org_id: epoch}
        assert await allowance.record_charges(writer, [charge]) == {"in-flight"}

        async def close() -> allowance.Closed:
            async with session_maker() as db:
                closed = await allowance.close_allowance_in_transaction(db, org_id, reason="test")
                await db.commit()
                return closed

        closing = asyncio.create_task(close())
        await asyncio.sleep(0.3)
        assert not closing.done(), "waiting for the write"
        await writer.commit()
    closed = await asyncio.wait_for(closing, 5)
    assert closed.folded.calls == 1 and closed.epoch == epoch
    async with session_maker() as db:
        assert await db.get(Hold, allowance.allowance_id(org_id)) is None
    assert await _state(org_id) == (before + held - 600, 0), "the hold paid for its call"


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs advisory locks")
async def test_a_charge_write_waits_for_a_close_in_progress_and_owes_the_balance(org_id, store):
    """The close got in first: the write waits for it, then finds no hold, so the charge comes
    out of the balance and the writer reports that it did."""
    epoch = await runtime.take(org_id, 600)
    async with session_maker() as closer:
        closed = await allowance.close_allowance_in_transaction(closer, org_id, reason="test")
        assert closed.epoch == epoch
        charge = allowance.Charge("late", org_id, "e.metered", None, None, 600, epoch)
        writing = asyncio.create_task(runtime._ChargeWriter._write([(charge, None)]))
        await asyncio.sleep(0.3)
        assert not writing.done(), "waiting for the close"
        await closer.commit()
    assert await asyncio.wait_for(writing, 5) == {org_id}, "the charge took from the balance"
    before, _ = await _state(org_id)
    async with session_maker() as db:
        assert (await allowance.fold_charges_in_transaction(db, org_id)).calls == 1
        await db.commit()
    assert await _state(org_id) == (before - 600, 0)


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_charge_write_takes_no_row_lock_on_the_hold(org_id, store):
    """A row lock on the hold beside the folds' and refills' updates made PostgreSQL write a
    MultiXact per charge write. The writer holds the hold guard instead and leaves the row as it
    was: its `xmax` has not moved, and another transaction locks it at once."""
    epoch = await runtime.take(org_id, 600)
    hold_id = allowance.allowance_id(org_id)
    xmax = text("SELECT xmax::text FROM hold WHERE id = :id")
    async with session_maker() as db:
        before = (await db.execute(xmax, {"id": hold_id})).scalar_one()
    charge = allowance.Charge("unlocked", org_id, "e.metered", 400, None, 600, epoch)
    async with session_maker() as writer:
        assert await allowance.holds_behind(writer, [org_id]) == {org_id: epoch}
        assert await allowance.record_charges(writer, [charge]) == {"unlocked"}
        async with session_maker() as other:
            assert (await other.execute(xmax, {"id": hold_id})).scalar_one() == before
            await other.execute(text("SELECT 1 FROM hold WHERE id = :id FOR UPDATE NOWAIT"),
                                {"id": hold_id})
            await other.rollback()
        await writer.commit()


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_close_waits_for_a_charge_write_from_before_the_guard(org_id, store):
    """A rolling deploy: a process from before the guard writes a charge under its key-share
    lock alone. The close's row lock waits for it, and applies the charge to its own hold."""
    epoch = await runtime.take(org_id, 600)
    before, held = await _state(org_id)
    charge = allowance.Charge("mixed-old-write", org_id, "e.metered", None, None, 600, epoch)
    async with session_maker() as writer:
        await writer.execute(select(Hold.id).where(Hold.id == allowance.allowance_id(org_id))
                             .with_for_update(read=True, key_share=True))
        assert await allowance.record_charges(writer, [charge]) == {"mixed-old-write"}

        async def close() -> allowance.Closed:
            async with session_maker() as db:
                closed = await allowance.close_allowance_in_transaction(db, org_id, reason="test")
                await db.commit()
                return closed

        closing = asyncio.create_task(close())
        await asyncio.sleep(0.3)
        assert not closing.done(), "waiting for the write"
        await writer.commit()
    assert (await asyncio.wait_for(closing, 5)).folded.calls == 1
    assert await _state(org_id) == (before + held - 600, 0), "the hold paid for its call"


async def test_deleting_a_team_locks_its_allowance_hold_before_its_queued_charges(org_id, store):
    """The order the charge writer uses: its guard, then the hold. The other way round, a writer
    holding the guard while it writes a charge again and a deletion that has deleted that charge
    wait on each other."""
    epoch = await runtime.take(org_id, 600)
    await _finish(org_id, "queued", epoch, 600, billable=True, actual_micro=400)

    async def delete() -> None:
        async with session_maker() as db:
            await cascade_delete_org(await db.get(Org, org_id), db)
            await db.rollback()

    seen = await _statements(delete)
    lock = next(i for i, text in enumerate(seen) if "from hold where hold.id in" in text)
    charge = next(i for i, text in enumerate(seen) if "delete from callcharge" in text)
    assert lock < charge
    assert infra_db._is_sqlite or seen[lock].endswith("for update")
    if not infra_db._is_sqlite:
        assert any("pg_advisory_xact_lock(" in text for text in seen[:lock]), "the hold guard first"


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs advisory locks")
async def test_a_team_deletion_waits_for_a_charge_write_in_progress_and_takes_its_charge(
        org_id, store):
    epoch = await runtime.take(org_id, 600)
    charge = allowance.Charge("before-delete", org_id, "e.metered", 400, None, 600, epoch)
    async with session_maker() as writer:
        assert await allowance.holds_behind(writer, [org_id]) == {org_id: epoch}
        assert await allowance.record_charges(writer, [charge]) == {"before-delete"}

        async def delete() -> None:
            async with session_maker() as db:
                await cascade_delete_org(await db.get(Org, org_id), db)
                await db.commit()

        deleting = asyncio.create_task(delete())
        await asyncio.sleep(0.3)
        assert not deleting.done(), "waiting for the write"
        await writer.commit()
    await asyncio.wait_for(deleting, 5)
    assert await _queued(org_id) == 0


async def test_teams_deleted_together_have_their_holds_locked_in_the_writers_order(
        org_id, store, monkeypatch):
    """The guards in the order of the teams' ids, then one statement for the holds: in any other
    order, two deletions of several teams could each hold what the other wants."""
    from treg.infra import team_guard

    teams, guarded, exclusive = [org_id + 7, org_id, org_id + 3], [], team_guard.exclusive

    async def noted(db, team, *, guard=team_guard.TEAM_GUARD):
        guarded.append((guard, team))
        await exclusive(db, team, guard=guard)

    monkeypatch.setattr(team_guard, "exclusive", noted)
    seen = await _statements(lambda: _lock_holds(teams))
    assert guarded == [(team_guard.HOLD_GUARD, team) for team in sorted(teams)]
    assert "order by hold.id" in seen[-1]
    if infra_db._is_sqlite:
        assert len(seen) == 1
    else:
        guards = [text for text in seen if "pg_advisory_xact_lock(" in text]
        assert len(guards) == len(teams) and len(seen) == len(teams) + 1


async def _lock_holds(org_ids) -> None:
    async with session_maker() as db:
        await lock_allowance_holds(db, org_ids)
        await db.rollback()


async def test_a_process_about_to_exit_wakes_a_freeze_that_is_pausing(org_id, store, monkeypatch):
    """The pause before the next attempt can be longer than the wait at exit. The store is
    back; the attempt must be made now."""
    monkeypatch.setattr(runtime, "_FREEZE_RETRY_S", 30.0)
    freeze, away = store.allowance_freeze, [True]

    async def sometimes_away(org, **kwargs):
        return None if away[0] else await freeze(org, **kwargs)

    monkeypatch.setattr(store, "allowance_freeze", sometimes_away)
    assert await runtime.freeze(org_id) is False
    away[0] = False
    assert await asyncio.wait_for(runtime.deliver_owed_freezes(timeout_s=2), 3) == 0
    assert store.counters[org_id]["frozen"] == 1


async def test_deleting_a_team_retires_its_counter(org_id, store):
    """The counter admits calls by the team's number alone. With the team gone it must admit
    none, for a new team that is given the number as well."""
    epoch = await runtime.take(org_id, 100)
    assert store.counters[org_id]["avail"] == CHUNK - 100
    async with session_maker() as db:
        await cascade_delete_org(await db.get(Org, org_id), db)
        await db.commit()
    assert (store.counters[org_id]["avail"], store.counters[org_id]["epoch"]) == (0, epoch + 1)
    assert await store.allowance_take(org_id, 1) == 0


async def test_the_writer_drops_a_charge_and_its_paid_mark_when_the_team_is_gone(org_id, store):
    """Nothing to queue, and no paid-question mark for a later team of the same number."""
    gone = org_id + 1_000
    charge = allowance.Charge("late", gone, "e.metered", 400, None, 600, 1)
    await runtime._ChargeWriter._write([(charge, (gone, "question"))])
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge).where(CallCharge.org_id == gone))).first() is None
        assert (await db.execute(
            select(ArchiveKeyOrg).where(ArchiveKeyOrg.org_id == gone))).first() is None


@pytest.mark.usefixtures("uncovered")
async def test_a_teams_freeze_does_not_wait_for_another_teams_write(org_id, store, monkeypatch):
    """One team's overrun is committed; the next team's write then fails. The first team's
    counter is still admitting calls, so its freeze cannot wait for the batch."""
    epoch = await runtime.take(org_id, 600)
    later_team = org_id + 1
    write_team = runtime._ChargeWriter._write_team

    async def second_fails(team, rows, again):
        if team == later_team:
            raise ConnectionError("database away")
        return await write_team(team, rows, again)

    monkeypatch.setattr(runtime._ChargeWriter, "_write_team", staticmethod(second_fails))
    rows = [(allowance.Charge("over", org_id, "e.metered", 900, None, 600, epoch), None),
            (allowance.Charge("other", later_team, "e.metered", 100, None, 100, None), None)]
    with pytest.raises(runtime._Unwritten) as unwritten:
        await runtime._ChargeWriter._write(rows)
    assert unwritten.value.orgs == {later_team}
    counter = store.counters[org_id]
    assert counter["frozen"] != counter["thawed"] and await _queued(org_id) == 1


@pytest.mark.parametrize(("all_orgs", "named", "excluded", "on"), [
    (False, True, False, True),    # named one by one
    (False, False, False, False),  # not named
    (True, False, False, True),    # every team
    (True, True, True, False),     # every team, but this one excluded
    (False, True, True, False),    # an exclusion wins over a name too
])
async def test_every_team_can_be_put_on_the_allowance_and_one_left_off(
        org_id, store, monkeypatch, all_orgs, named, excluded, on):
    settings = get_settings()
    monkeypatch.setattr(settings, "money_allowance_all_orgs", all_orgs)
    monkeypatch.setattr(settings, "money_allowance_org_ids", [org_id] if named else [])
    monkeypatch.setattr(settings, "money_allowance_excluded_org_ids", [org_id] if excluded else [])
    assert runtime.listed(org_id) is on and runtime.enabled_for(org_id) is on
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="direct-1", allow_allowance=True)
    assert bool(mk.allowance_epoch) is on
    assert await _per_call_holds(org_id) == ([] if on else ["direct-1"])


async def test_with_every_team_on_every_team_is_counted_and_only_the_named_get_their_own_line(
        org_id, store, monkeypatch, skip_lines):
    settings = get_settings()
    monkeypatch.setattr(settings, "money_allowance_all_orgs", True)
    monkeypatch.setattr(settings, "money_allowance_org_ids", [])
    clock = [1000.0]
    monkeypatch.setattr(call_reserve.time, "monotonic", lambda: clock[0])
    caller, first = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(first, caller, call_ref="direct-1", allow_allowance=False)
    assert skip_lines() == []
    monkeypatch.setattr(settings, "money_allowance_org_ids", [org_id])
    clock[0] += call_reserve._SKIP_LOG_EVERY_S
    second = _call(org_id)
    await call_reserve._platform_reserve(second, caller, call_ref="direct-2", allow_allowance=False)
    held = first.reserved_micro
    assert held > 0
    assert skip_lines() == [_total("not_allowed", 1, held, [[org_id, 1, held]]),
                            _skip(org_id, "not_allowed", 1)]


async def test_the_allowance_is_off_where_the_database_is_not_postgresql(org_id, store, monkeypatch):
    assert runtime.enabled_for(org_id)
    monkeypatch.setattr(runtime, "_database_supported", lambda: False)
    assert not runtime.enabled_for(org_id)


async def test_a_hold_whose_counter_was_retired_keeps_what_calls_in_flight_stand_on(
        org_id, store, monkeypatch):
    """A deletion of the team retired the counter and then did not commit. The store will take
    nothing more for that hold, so nothing is added to it; and a call admitted before still
    stands on its money, so nothing is returned until the sweep knows it idle."""
    old = await runtime.take(org_id, 700)
    async with session_maker() as db:
        stamped = next(h for h in await ledger.open_holds_of(db, org_id) if h.allowance).heartbeat_at
    await store.allowance_retire(org_id, old, 60_000)
    assert await runtime.take(org_id, 100) is None
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK), "nothing added, nothing returned"
    async with session_maker() as db:
        hold = next(h for h in await ledger.open_holds_of(db, org_id) if h.allowance)
        assert hold.heartbeat_at == stamped, "its deadline is not moved on"
    assert await _finish(org_id, "in-flight", old, 700, billable=True, actual_micro=700) == 700
    await _fold(org_id)
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK - 700), "paid from the hold it took from"
    async with session_maker() as db:  # the idle sweep, once no call can still stand on it
        await allowance.close_allowance_in_transaction(db, org_id, reason="idle")
        await db.commit()
    monkeypatch.setattr(runtime, "_refused_until", {})
    new = await runtime.take(org_id, 100)
    assert new and new > old + 1
    assert await _state(org_id) == (GRANT - 700 - CHUNK, CHUNK)


async def test_a_freeze_the_store_refuses_one_team_does_not_keep_another_teams_charge_unwritten(
        org_id, store, monkeypatch):
    """The first team's overrun is committed and its freeze not taken. The second team's charge
    has nothing to do with that: it is written, not left in this process's memory."""
    earlier_team, epoch = org_id - 1, await runtime.take(org_id, 100)
    async with session_maker() as db:
        db.add(Org(id=earlier_team, name="earlier", slug=uuid4().hex))
        await db.commit()

    async def refuses(org, **kwargs):
        return None

    monkeypatch.setattr(store, "allowance_freeze", refuses)
    rows = [(allowance.Charge("over", earlier_team, "e.metered", 900, None, 600, None), None),
            (allowance.Charge("plain", org_id, "e.metered", 100, None, 100, epoch), None)]
    with pytest.raises(runtime._Unwritten) as unwritten:
        await runtime._ChargeWriter._write(rows)
    assert unwritten.value.orgs == {earlier_team}, "the team whose freeze was not taken"
    assert await _queued(earlier_team) == 1 and await _queued(org_id) == 1


async def test_one_teams_failed_write_leaves_another_teams_calls_confirmed(
        org_id, store, monkeypatch):
    """Two teams' charges share a batch and one team's write keeps failing. The other team's
    rows are committed: its call is told so, and answers with what the ledger took, while only
    the failing team's rows are kept to be written again."""
    later_team = org_id + 1
    write_team, attempts = runtime._ChargeWriter._write_team, []

    async def later_team_fails(team, rows, again):
        attempts.append((team, again))
        if team == later_team:
            raise ConnectionError("database away")
        return await write_team(team, rows, again)

    monkeypatch.setattr(runtime._ChargeWriter, "_write_team", staticmethod(later_team_fails))
    monkeypatch.setattr(runtime._ChargeWriter, "_retry", lambda self: asyncio.sleep(0))
    await _instantly(monkeypatch)
    epoch = await runtime.take(org_id, 100)
    writer = runtime._charges
    ours = writer.submit(allowance.Charge("ours", org_id, "e.metered", 100, None, 100, epoch), None)
    theirs = writer.submit(
        allowance.Charge("theirs", later_team, "e.metered", 100, None, 100, None), None)
    assert ((await ours).confirmed, (await theirs).confirmed) == (True, False)
    assert ours.done() and not (await ours).from_fold
    assert attempts == [(org_id, False), (later_team, False), (later_team, True)], (
        "only the team that failed is written again")
    assert [charge.call_id for charge, _ in writer._unconfirmed] == ["theirs"]
    assert writer.owed == 1 and await _queued(org_id) == 1


async def test_the_retry_writes_the_teams_it_can_and_keeps_the_rest(org_id, store, monkeypatch):
    """Unconfirmed rows of two teams: one team's write works again, the other's still fails.
    The first is written and forgotten; the second stays, behind anything else waiting."""
    later_team = org_id + 1
    write_team, failing = runtime._ChargeWriter._write_team, [True]

    async def later_team_fails(team, rows, again):
        if team == later_team and failing[0]:
            raise ConnectionError("database away")
        return await write_team(team, rows, again)

    monkeypatch.setattr(runtime._ChargeWriter, "_write_team", staticmethod(later_team_fails))
    await _instantly(monkeypatch)
    async with session_maker() as db:
        db.add(Org(id=later_team, name="later", slug=uuid4().hex))
        await db.commit()
    writer = runtime._charges
    writer._unconfirmed = [
        (allowance.Charge("theirs", later_team, "e.metered", 100, None, 100, None), None),
        (allowance.Charge("ours", org_id, "e.metered", 100, None, 100, None), None)]
    writer.owed = 2
    retry = asyncio.create_task(writer._retry())
    for _ in range(200):
        await asyncio.sleep(0)
        if await _queued(org_id) == 1:
            break
    assert await _queued(org_id) == 1 and writer.owed == 1
    assert [charge.call_id for charge, _ in writer._unconfirmed] == ["theirs"]
    failing[0] = False
    await retry
    assert writer._unconfirmed == [] and writer.owed == 0 and await _queued(later_team) == 1


async def test_the_writer_holds_one_teams_hold_at_a_time(org_id, store):
    """A batch for two teams is two transactions, so no order between their holds exists for a
    deletion of several teams to contradict."""
    other = org_id + 1
    async with session_maker() as db:
        db.add(Org(id=other, name="other", slug=uuid4().hex))
        await db.commit()
    rows = [(allowance.Charge(f"c-{team}", team, "e.metered", 400, None, 600, None), None)
            for team in (other, org_id)]
    seen = await _statements(lambda: runtime._ChargeWriter._write(rows))
    inserts = [i for i, text in enumerate(seen) if text.startswith("insert into callcharge")]
    holds = [i for i, text in enumerate(seen) if " from hold " in text]
    assert len(inserts) == 2 and len(holds) == 2, "each team's hold read with its own insert"
    assert await _queued(org_id) == 1 and await _queued(other) == 1


async def test_a_charge_carries_the_hold_its_call_took_from(org_id, store):
    epoch = await runtime.take(org_id, 600)
    assert await _finish(org_id, "call", epoch, 600, billable=True, actual_micro=400) == 400
    async with session_maker() as db:
        named = (await db.execute(select(CallCharge.hold_created_at).where(
            CallCharge.call_id == "call"))).scalar_one()
        hold = next(h for h in await ledger.open_holds_of(db, org_id) if h.allowance)
    assert named == hold.created_at and allowance._epoch(hold) == epoch


async def test_a_balance_that_cannot_refill_drains_the_allowance_for_the_exact_path(
        org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    epoch = await runtime.take(org_id, GRANT - 1_000)
    await _finish(org_id, "call-1", epoch, GRANT - 1_000, billable=True, actual_micro=GRANT - 1_000)
    assert store.counters[org_id]["avail"] == 1_000
    assert await runtime.take(org_id, 5_000) is None
    assert store.counters[org_id]["avail"] == 0
    assert await _state(org_id) == (1_000, 0)
    assert await runtime.take(org_id, 500) is None  # cooling down: no refill per call
    monkeypatch.setattr(runtime, "_refused_until", {})
    assert await runtime.take(org_id, 500) is None  # less than a chunk left: still the exact path
    assert await _state(org_id) == (1_000, 0)


async def test_a_team_with_no_balance_opens_nothing(org_id, store):
    assert await runtime.take(org_id, GRANT + 1) is None
    assert await _state(org_id) == (GRANT, 0)
    assert store.counters == {}


async def test_per_team_state_of_idle_teams_is_dropped_once_it_grows(org_id, store, monkeypatch):
    """Teams refused a refill leave a lock, a refill count and a cooldown each. Past the bound
    the idle ones go, so the maps follow the busy teams, not every team a process ever met."""
    monkeypatch.setattr(runtime, "_money_locks", {})
    monkeypatch.setattr(runtime, "_refills", {})
    monkeypatch.setattr(runtime, "_TEAM_STATE_PRUNE_AT", 4)
    monkeypatch.setattr(runtime, "_REFUSAL_COOLDOWN_S", 0.0)
    for team in range(10):
        refused = org_id + 1000 + team  # no such team: nothing to refill from
        assert await runtime.take(refused, 600) is None
    assert len(runtime._money_locks) <= 4
    assert len(runtime._refills) <= 4 and len(runtime._refused_until) <= 4


@pytest.mark.parametrize("taking", [True, False])
async def test_a_team_taking_keeps_its_refill_count_through_a_prune(
        org_id, store, monkeypatch, taking):
    """A caller compares the count before and after its take: dropped in between and rebuilt by
    the take's own refill, it would read the same and hide the refill."""
    monkeypatch.setattr(runtime, "_money_locks", {})
    monkeypatch.setattr(runtime, "_TEAM_STATE_PRUNE_AT", 2)
    monkeypatch.setattr(runtime, "_refills", {org_id: 1, org_id + 1: 1, org_id + 2: 1})
    if taking:
        runtime._taking[org_id] = 1
    runtime._prune_if_full()
    assert (org_id in runtime._refills) is taking
    assert org_id + 1 not in runtime._refills


async def test_busy_teams_past_the_bound_do_not_make_every_new_team_scan(
        org_id, store, monkeypatch):
    """A prune that keeps most teams waits until the maps have doubled before the next one."""
    monkeypatch.setattr(runtime, "_money_locks", {})
    monkeypatch.setattr(runtime, "_refills", {})
    monkeypatch.setattr(runtime, "_TEAM_STATE_PRUNE_AT", 2)
    prunes = []
    prune = runtime._prune
    monkeypatch.setattr(runtime, "_prune", lambda: (prunes.append(1), prune()))
    held = []
    for team in range(9):
        held.append(lock := runtime.money_lock(org_id + team))
        await lock.acquire()
    assert len(prunes) == 3
    for lock in held:
        lock.release()


async def test_a_lock_in_use_or_waited_for_is_never_dropped(org_id, store, monkeypatch):
    """Two calls of a team must meet on one lock: one held, or one a caller waits for, stays."""
    monkeypatch.setattr(runtime, "_money_locks", {})
    monkeypatch.setattr(runtime, "_TEAM_STATE_PRUNE_AT", 2)
    held, waited = runtime.money_lock(org_id), runtime.money_lock(org_id + 1)
    await held.acquire()
    await waited.acquire()
    waiter = asyncio.create_task(waited.acquire())
    await asyncio.sleep(0)
    waited.release()  # free now, but the waiter has not taken it yet
    runtime.money_lock(org_id + 2)
    runtime.money_lock(org_id + 3)
    assert runtime.money_lock(org_id) is held and runtime.money_lock(org_id + 1) is waited
    await waiter
    waited.release()
    held.release()


async def test_a_daily_cap_with_no_room_for_a_refill_sends_the_call_to_the_exact_path(org_id, store):
    assert await runtime.take(org_id, 600, daily_cap_micro=CHUNK - 1) is None
    assert await _state(org_id) == (GRANT, 0)


async def test_a_counter_no_longer_fresh_is_refreshed_and_topped_up_by_a_refill(org_id, store):
    epoch = await runtime.take(org_id, 600)
    store.expire()
    assert await runtime.take(org_id, 600) == epoch
    assert store.counters[org_id]["avail"] == CHUNK - 600
    assert await _state(org_id) == (GRANT - CHUNK - 600, CHUNK + 600)


async def test_a_store_that_cannot_answer_sends_the_call_to_the_exact_path(org_id, monkeypatch):
    monkeypatch.setattr(kv, "store", lambda: kv.LocalStore())
    monkeypatch.setattr(runtime, "_refused_until", {})
    assert await runtime.take(org_id, 600) is None
    assert await _state(org_id) == (GRANT, 0)


async def test_a_refill_that_fails_sends_the_call_to_the_exact_path(org_id, store, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(allowance, "refill_allowance_in_transaction", broken)
    assert await runtime.take(org_id, 600) is None
    assert store.leases == {}


# ---- through the call path's own reserve, settle and cancel ------------------------------------
async def _caller(org_id: int) -> Caller:
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        user = User(email=f"{uuid4().hex}@example.invalid")
        db.add(user)
        await db.flush()
        membership = Membership(user_id=user.id, org_id=org_id, role="owner", token_hash=uuid4().hex)
        db.add(membership)
        await db.commit()
        for row in (org, user, membership):
            await db.refresh(row)
            db.expunge(row)
        return Caller(membership, user, org, None)


def _call(org_id: int, estimate: int = 600, **fields) -> MarketplaceCall:
    return MarketplaceCall(
        tool=Tool(org_id=org_id, name="test", owner="test@example.invalid",
                  base_url="https://example.invalid", host="example.invalid"),
        upstream="https://example.invalid/call", consumed=set(), endpoint_id="test.allowance",
        provider="test", tier="platform", cost_type="per_call", estimate_micro=estimate,
        settlement_basis={"amount": {"kind": "observed"}, "fallback_micro": estimate}, **fields)


async def _per_call_holds(org_id: int) -> list[str]:
    async with session_maker() as db:
        return [h.id for h in await ledger.open_holds_of(db, org_id) if not h.allowance]


async def test_an_eligible_call_reserves_and_settles_without_a_hold_of_its_own(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="direct-1", allow_allowance=True)
    assert mk.call_id == "direct-1" and mk.allowance_epoch and mk.reserved_micro == 600
    assert await _per_call_holds(org_id) == []
    finalized = []
    assert await call_settle._platform_settle(
        mk, 200, observed_override=450, finalized=lambda: finalized.append(1)) == (450, 450)
    assert mk.call_id is None and mk.allowance_epoch is None and finalized == [1]
    assert store.counters[org_id]["avail"] == CHUNK - 450
    assert await call_settle._platform_settle(mk, 200, observed_override=450) == (0, None)
    async with session_maker() as db:
        row = (await db.execute(select(CallCharge))).scalar_one()
    assert (row.call_id, row.amount_micro, row.endpoint_id) == ("direct-1", 450, "test.allowance")
    assert row.meta["provider"] == "test" and row.meta["status_code"] == 200
    assert (await _fold(org_id)).consumed_micro == 450
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK - 450)


async def test_an_eligible_call_the_provider_never_answered_returns_its_take(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="direct-1", allow_allowance=True)
    assert await call_settle._platform_settle(mk, None, reason="network") == (0, None)
    assert store.counters[org_id]["avail"] == CHUNK
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge))).first() is None


async def test_a_cancelled_eligible_call_returns_its_take(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="direct-1", allow_allowance=True)
    await call_settle._finish_cancelled_call(None, mk, "direct-1")
    assert mk.allowance_epoch is None and store.counters[org_id]["avail"] == CHUNK
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)


async def test_a_keyed_call_is_marked_in_flight_until_its_charge_is_written(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(
        mk, caller, call_ref="keyed-1", allow_allowance=True, mark_in_flight=True)
    assert mk.allowance_epoch and mk.allowance_marked and store.marks == {"keyed-1"}
    assert await _per_call_holds(org_id) == []
    assert await call_settle._platform_settle(mk, 200, observed_override=450) == (450, 450)
    assert store.marks == set() and not mk.allowance_marked
    assert await _queued(org_id) == 1


async def test_a_cancelled_keyed_call_clears_its_mark(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(
        mk, caller, call_ref="keyed-1", allow_allowance=True, mark_in_flight=True)
    await call_settle._finish_cancelled_call(None, mk, "keyed-1")
    assert store.marks == set() and store.counters[org_id]["avail"] == CHUNK


async def _pending_claim(caller: Caller, key: str, call_ref: str) -> tuple[int, str, str]:
    from datetime import datetime, timedelta, timezone

    from treg.models import IdempotentCall
    async with session_maker() as db:
        db.add(IdempotentCall(
            org_id=caller.org.id, membership_id=caller.membership.id, key=key,
            request_fingerprint="", endpoint_id="test.allowance", status="pending", call_ref=call_ref,
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)))
        await db.commit()
    return (caller.membership.id, key, call_ref)


async def _claim_kept(key: str) -> bool:
    from treg.models import IdempotentCall
    async with session_maker() as db:
        return (await db.execute(select(IdempotentCall).where(
            IdempotentCall.key == key))).first() is not None


@pytest.mark.parametrize("cancelled", ["before_settle", "while_its_charge_is_written"])
async def test_a_cancelled_keyed_call_keeps_its_claim_once_its_charge_is_queued(
        org_id, store, monkeypatch, cancelled):
    """A charge handed to the writer stands whatever happens to the request, so the key must not
    run again: the claim stays for a retry to resolve from the charge. A call cancelled before
    anything was charged gives its label back."""
    caller, mk = await _caller(org_id), _call(org_id)
    claim = await _pending_claim(caller, "cancel-label", "keyed-1")
    await call_reserve._platform_reserve(
        mk, caller, call_ref="keyed-1", allow_allowance=True, mark_in_flight=True)
    if cancelled == "while_its_charge_is_written":
        monkeypatch.setattr(get_settings(), "money_allowance_linger_ms", 200)
        settle = asyncio.create_task(call_settle._platform_settle(mk, 200, observed_override=450))
        while not runtime._charges._pending:
            await asyncio.sleep(0)
        settle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await settle
    await call_settle._finish_cancelled_call(claim, mk, "keyed-1")
    if cancelled == "before_settle":
        assert not await _claim_kept("cancel-label")
        assert store.counters[org_id]["avail"] == CHUNK
        return
    assert await _claim_kept("cancel-label")
    await runtime._charges._task
    assert await _queued(org_id) == 1 and store.marks == set()


async def test_an_unmarked_call_is_not_marked(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="direct-1", allow_allowance=True)
    assert mk.allowance_epoch and not mk.allowance_marked and store.marks == set()


@pytest.mark.parametrize(("refused", "reason"), [
    ("mark", "in_flight_unmarked"), ("take", "take_refused")])
async def test_a_keyed_call_the_allowance_cannot_serve_keeps_its_hold_and_no_mark(
        org_id, store, monkeypatch, skip_lines, refused, reason):
    """No mark, no take: a stale claim could not see the call. A refused take leaves no mark
    behind either: the call's own hold is what a stale claim reads."""
    caller, mk = await _caller(org_id), _call(org_id)
    if refused == "mark":
        store.mark_answer = False
    else:
        async def no_take(*args, **kwargs):
            return None
        monkeypatch.setattr(runtime, "take", no_take)
    await call_reserve._platform_reserve(
        mk, caller, call_ref="keyed-1", allow_allowance=True, mark_in_flight=True)
    assert mk.allowance_epoch is None and not mk.allowance_marked and store.marks == set()
    assert await _per_call_holds(org_id) == ["keyed-1"]
    assert skip_lines() == [_skip(org_id, reason, 1)]


async def test_a_take_whose_refill_money_admission_turns_away_is_counted_as_such(
        org_id, store, monkeypatch, skip_lines):
    """The counter is empty and the team's money queue is busy: the refill gives up on its
    admission and the call is counted as having met a busy queue, not a short balance."""
    monkeypatch.setattr(get_settings(), "money_admission_enabled", True)
    monkeypatch.setattr(get_settings(), "money_admission_wait_s", 0.05)
    store.leases[f"money-admission:org:{org_id}"] = "an exact settle"
    caller, mk = await _caller(org_id), _call(org_id)
    noted: list[int] = []

    def note(team):
        noted.append(team)

    monkeypatch.setattr(team_backpressure, "note_admission_timeout", note)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(mk, caller, call_ref="busy-1", allow_allowance=True)
    assert refused.value.status_code == 429 and mk.allowance_epoch is None
    assert skip_lines() == [_skip(org_id, "refill_admission_busy", 1)]
    # the refill's and the exact path's turn-away both count toward the team's backpressure
    assert noted == [org_id, org_id]


async def test_a_take_refused_after_a_refill_it_did_not_run_was_turned_away_is_not_blamed_on_it(
        org_id, store, monkeypatch, skip_lines):
    """A background refill of the team was just turned away by money admission, then a call is
    refused for another reason (the charge writer is behind). The call ran no refill, so it is
    counted as `take_refused`."""
    monkeypatch.setattr(get_settings(), "money_admission_enabled", True)
    monkeypatch.setattr(get_settings(), "money_admission_wait_s", 0.05)
    lease = f"money-admission:org:{org_id}"
    store.leases[lease] = "an exact settle"
    await asyncio.create_task(runtime._refill(org_id, 0, 0))
    del store.leases[lease]
    monkeypatch.setattr(runtime._charges, "behind", lambda: True)
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="behind-1", allow_allowance=True)
    assert mk.allowance_epoch is None
    assert skip_lines() == [_skip(org_id, "take_refused", 1)]


def _admission_on(monkeypatch, wait_s: float) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "money_admission_enabled", True)
    monkeypatch.setattr(settings, "money_admission_org_ids", [])
    monkeypatch.setattr(settings, "money_admission_wait_s", wait_s)


async def _exact_reserve(org_id: int, entered: list[float], hold_s: float = 0.02) -> None:
    """One exact-path reserve of the team: it holds the team's money admission for a while."""
    try:
        async with runtime.money_admission.admit([org_id], operation="reserve"):
            entered.append(time.monotonic())
            await asyncio.sleep(hold_s)
    except runtime.money_admission.ReserveAdmissionTimeout:
        pass


async def test_a_refill_takes_its_turn_ahead_of_the_teams_queued_exact_reserves(
        org_id, store, monkeypatch):
    """A hundred exact-path reserves of the team queue for its money admission, two seconds of
    turns in all. The refill they wait on does not join the end of that line: it has the next
    turn, well inside its own wait."""
    _admission_on(monkeypatch, 1.0)
    entered: list[float] = []
    queued = [asyncio.create_task(_exact_reserve(org_id, entered)) for _ in range(100)]
    while not entered:
        await asyncio.sleep(0.001)
    started = time.monotonic()
    assert await runtime._refill(org_id, 0, 0)
    assert time.monotonic() - started < 0.25
    assert sum(at < started + 0.25 for at in entered) <= 3, "one or two turns, not the queue"
    await asyncio.gather(*queued)
    assert store.counters[org_id]["avail"] == CHUNK
    assert not any(key.endswith(":claim") for key in store.leases)


async def test_a_call_waiting_on_a_refill_and_a_starved_fold_each_get_their_turn(
        org_id, store, monkeypatch, caplog):
    """The whole road of both: a call's refill and the fold of a starved queue meet first at the
    team's allowance lease, where the fold's claim orders them, then each takes its admission
    turn ahead of the team's queued exact-path reserves. Another session holds the lease until
    the fold has claimed it, so the fold's ordinary visit is skipped and its starved turn runs.
    The call gets its money within its refill wait and the queue is folded within the fold's
    turn; no claim is left behind."""
    _admission_on(monkeypatch, 1.0)
    await _queue_charge(org_id, "queued", 60)
    admit, asked = runtime.money_admission.admit, []

    def recorded(org_ids, *args, operation, priority=False, **kwargs):
        asked.append((operation, priority))
        return admit(org_ids, *args, operation=operation, priority=priority, **kwargs)

    monkeypatch.setattr(runtime.money_admission, "admit", recorded)
    lease, claim = runtime.money_key(org_id), runtime.fold_claim_key(org_id)
    store.leases[lease] = "another session"

    async def give_back_once_claimed() -> None:
        while claim not in store.leases:
            await asyncio.sleep(0.001)
        del store.leases[lease]

    entered: list[float] = []
    queued = [asyncio.create_task(_exact_reserve(org_id, entered)) for _ in range(100)]
    while not entered:
        await asyncio.sleep(0.001)
    holder = asyncio.create_task(give_back_once_claimed())
    started = time.monotonic()

    async def call() -> tuple[int | None, float]:
        epoch = await runtime.take(org_id, 600)
        return epoch, time.monotonic() - started

    async def fold() -> tuple[int, float]:
        folded = await allowance_sweep.fold_queued_once(session_maker)
        return folded, time.monotonic() - started

    with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
        (epoch, call_s), (folded, fold_s) = await asyncio.gather(call(), fold())
    await asyncio.gather(holder, *queued)
    assert epoch and call_s < runtime._REFILL_WAIT_S
    assert folded == 1 and await _queued(org_id) == 0
    assert fold_s < allowance_sweep._STARVED_TURN_S
    assert any(r.getMessage().startswith(f"allowance_fold_starved org_id={org_id} ")
               for r in caplog.records), "folded in its starved turn"
    assert ("close", True) in asked and ("reserve", True) in asked
    assert claim not in store.leases
    assert not any(key.endswith(":claim") for key in store.leases)


async def test_a_frozen_counters_refill_waits_its_turn_without_a_claim(
        org_id, store, monkeypatch):
    """A frozen counter's refill folds the whole queue under the lease, so it waits in line as
    the team's other money work does; the ordinary refill claims the next turn."""
    _admission_on(monkeypatch, 1.0)
    admit, asked = runtime.money_admission.admit, []

    def recorded(org_ids, *args, operation, priority=False, **kwargs):
        if operation == "reserve":
            asked.append(priority)
        return admit(org_ids, *args, operation=operation, priority=priority, **kwargs)

    monkeypatch.setattr(runtime.money_admission, "admit", recorded)
    assert await runtime._refill(org_id, 0, 0)
    await store.allowance_freeze(org_id)
    assert await runtime._refill(org_id, 0, 0)
    assert asked == [True, False]
    counter = store.counters[org_id]
    assert counter["frozen"] == counter["thawed"], "the frozen refill thawed the counter"


async def test_a_freeze_that_lands_while_a_frozen_refill_waits_its_turn_is_lifted_by_it(
        org_id, store, monkeypatch):
    """The refill's transaction starts after the freeze, so it has that charge in front of it."""
    assert await runtime._refill(org_id, 0, 0)
    await store.allowance_freeze(org_id)
    admit = runtime.money_admission.admit

    @contextlib.asynccontextmanager
    async def admitted_after_another_freeze(*args, **kwargs):
        async with admit(*args, **kwargs) as lease:
            await store.allowance_freeze(org_id)
            yield lease

    monkeypatch.setattr(runtime.money_admission, "admit", admitted_after_another_freeze)
    assert await runtime._refill(org_id, 0, 0)
    counter = store.counters[org_id]
    assert (counter["frozen"], counter["thawed"]) == (2, 2)


@pytest.fixture
def skip_lines(monkeypatch, caplog):
    """`skip_lines()` is every skip line the default sink wrote, as raw text."""
    monkeypatch.setattr(call_reserve, "_skips", {})
    monkeypatch.setattr(call_reserve, "_skip_totals", {})
    caplog.set_level(logging.INFO, logger=call_reserve._skip_log.name)
    out = io.StringIO()
    sinks = [h for h in call_reserve._skip_log.handlers if type(h) is logging.StreamHandler]
    assert sinks and not call_reserve._skip_log.propagate
    for handler in sinks:
        monkeypatch.setattr(handler, "stream", out)
    return lambda: [line for line in out.getvalue().splitlines() if line]


def _skip(org_id: int, reason: str, calls: int) -> str:
    return "allowance_skipped " + json.dumps(
        {"org_id": org_id, "reason": reason, "calls": calls}, separators=(",", ":"))


def _total(reason: str, calls: int, held_micro: int, top: list, orgs: int | None = None,
           window_s: float = call_reserve._SKIP_LOG_EVERY_S, as_direct: dict | None = None) -> str:
    return "allowance_skips " + json.dumps(
        {"reason": reason, "calls": calls, "held_micro": held_micro,
         "orgs": len(top) if orgs is None else orgs, "window_s": window_s, "top": top,
         **({"as_direct": as_direct} if as_direct else {})},
        separators=(",", ":"))


@pytest.mark.parametrize(("why", "reason"), [
    ("not_allowed_by_the_caller", "not_allowed"), ("team_not_listed", None),
    ("tagged", "tagged"), ("child_call", "child_call:routed"), ("billed_oauth", "billed_oauth"),
    ("routed_child", "deferred_settle"), ("store_unavailable", "take_refused"),
])
async def test_every_other_call_keeps_its_own_hold_and_a_listed_team_logs_why(
        org_id, store, monkeypatch, skip_lines, why, reason):
    caller, mk, meta, call_ref, allow = await _caller(org_id), _call(org_id), CallMeta(tags={}), "c-1", True
    if why == "not_allowed_by_the_caller":
        allow = False
    elif why == "team_not_listed":
        monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    elif why == "tagged":
        meta = CallMeta(tags={"user": "u1"})
    elif why == "child_call":
        call_ref = "c-1:r1"
    elif why == "billed_oauth":
        mk = _call(org_id, billed_oauth=True)
    elif why == "routed_child":
        mk = _call(org_id, deferred=[])
    elif why == "store_unavailable":
        monkeypatch.setattr(kv, "store", lambda: kv.LocalStore())
    await call_reserve._platform_reserve(mk, caller, meta, call_ref, allow_allowance=allow)
    assert mk.allowance_epoch is None and mk.call_id == call_ref
    assert await _per_call_holds(org_id) == [call_ref]
    assert store.counters == {}
    assert skip_lines() == ([] if reason is None else [_skip(org_id, reason, 1)])


def _skipped(org_id: int, reason: str, held_micro: int) -> None:
    """A skip whose exact-path hold of `held_micro` then committed."""
    call_reserve._note_allowance_skip(org_id, reason, held_micro)


def test_skips_are_logged_once_a_minute_per_team_and_reason_with_their_count(
        monkeypatch, skip_lines):
    org_id = 7
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [org_id])
    clock = [1000.0]
    monkeypatch.setattr(call_reserve.time, "monotonic", lambda: clock[0])
    for _ in range(3):
        _skipped(org_id, "not_allowed", 10)
    _skipped(org_id, "tagged", 10)
    clock[0] += call_reserve._SKIP_LOG_EVERY_S
    _skipped(org_id, "not_allowed", 10)
    assert skip_lines() == [_skip(org_id, "not_allowed", 1), _skip(org_id, "tagged", 1),
                            _total("not_allowed", 3, 30, [[org_id, 3, 30]]),
                            _skip(org_id, "not_allowed", 3)]


def test_every_team_counts_toward_one_line_per_reason_a_minute_naming_the_teams_that_held_most(
        monkeypatch, skip_lines):
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    clock = [1000.0]
    monkeypatch.setattr(call_reserve.time, "monotonic", lambda: clock[0])
    for org_id in range(1, 8):
        for _ in range(org_id):
            _skipped(org_id, "child_call:routed", 100 * (8 - org_id))
    _skipped(1, "tagged", 5)
    assert skip_lines() == [], "no team named: nothing until the minute is up"
    clock[0] += call_reserve._SKIP_LOG_EVERY_S + 0.04
    call_reserve._note_allowance_skip(1, "child_call:routed", 0)
    # Team n sent n calls of 100 * (8 - n) each: team 4 held the most; a tie goes to more calls.
    assert skip_lines() == [_total("child_call:routed", 28, 8400,
                                   [[4, 4, 1600], [5, 5, 1500], [3, 3, 1500], [6, 6, 1200],
                                    [2, 2, 1200]], orgs=7, window_s=60.0)]


def test_a_minute_naming_too_many_teams_is_logged_early(monkeypatch, skip_lines):
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    monkeypatch.setattr(call_reserve, "_SKIP_TEAMS_MAX", 2)
    clock = [1000.0]
    monkeypatch.setattr(call_reserve.time, "monotonic", lambda: clock[0])
    for org_id in (1, 2, 1):
        _skipped(org_id, "tagged", 10)
    assert skip_lines() == [], "a team already counted adds no room"
    clock[0] += 1
    _skipped(3, "tagged", 10)
    assert skip_lines() == [_total("tagged", 3, 30, [[1, 2, 20], [2, 1, 10]], window_s=1.0)]
    assert call_reserve._skip_totals["tagged"]["orgs"] == {3: [1, 10]}


def test_a_team_that_held_nothing_is_counted_but_never_in_the_top(monkeypatch, skip_lines):
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    clock = [1000.0]
    monkeypatch.setattr(call_reserve.time, "monotonic", lambda: clock[0])
    _skipped(1, "tagged", 0)
    _skipped(2, "tagged", 10)
    clock[0] += call_reserve._SKIP_LOG_EVERY_S
    _skipped(3, "tagged", 0)
    assert skip_lines() == [_total("tagged", 2, 10, [[2, 1, 10]], orgs=2)]
    clock[0] += call_reserve._SKIP_LOG_EVERY_S
    _skipped(3, "tagged", 0)
    assert skip_lines()[-1] == _total("tagged", 1, 0, [], orgs=1)


async def test_a_skipped_call_s_committed_hold_is_counted_when_the_call_is_cancelled_after(
        org_id, store, monkeypatch, skip_lines):
    """Cancelled while its money session closes: the hold is committed, so it is counted."""
    admit = call_reserve.reserve_admission

    @contextlib.asynccontextmanager
    async def cancelled_on_the_way_out(org):
        async with admit(org):
            yield
        raise asyncio.CancelledError

    monkeypatch.setattr(call_reserve, "reserve_admission", cancelled_on_the_way_out)
    caller, mk = await _caller(org_id), _call(org_id)
    with pytest.raises(asyncio.CancelledError):
        await call_reserve._platform_reserve(mk, caller, call_ref="c-1", allow_allowance=False)
    assert await _per_call_holds(org_id) == ["c-1"]
    total = call_reserve._skip_totals["not_allowed"]
    assert (total["calls"], total["held_micro"]) == (1, mk.reserved_micro)


async def test_a_skipped_call_s_hold_is_counted_when_the_cancel_lands_inside_the_commit(
        org_id, store, monkeypatch, skip_lines):
    """The database committed, then the cancellation reached `commit()` before it returned."""
    maker = call_reserve.session_maker

    def committing_then_cancelled():
        session = maker()
        commit = session.commit

        async def cancelled_commit():
            await commit()
            raise asyncio.CancelledError

        session.commit = cancelled_commit
        return session

    monkeypatch.setattr(call_reserve, "session_maker", committing_then_cancelled)
    caller, mk = await _caller(org_id), _call(org_id)
    with pytest.raises(asyncio.CancelledError):
        await call_reserve._platform_reserve(mk, caller, call_ref="c-1", allow_allowance=False)
    assert await _per_call_holds(org_id) == ["c-1"]
    total = call_reserve._skip_totals["not_allowed"]
    assert (total["calls"], total["held_micro"]) == (1, mk.reserved_micro)


async def test_a_skipped_call_the_balance_refuses_counts_as_a_call_that_held_nothing(
        org_id, store, skip_lines):
    caller = await _caller(org_id)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(_call(org_id, estimate=GRANT + 1), caller,
                                             call_ref="c-1", allow_allowance=False)
    assert refused.value.status_code == 402 and await _per_call_holds(org_id) == []
    total = call_reserve._skip_totals["not_allowed"]
    assert (total["calls"], total["held_micro"], total["orgs"]) == (1, 0, {org_id: [1, 0]})


@pytest.mark.parametrize(("call_ref", "reason"), [
    (None, "no_call_ref"), ("c-1:r1", "child_call:routed"), ("c-1:overflow", "child_call:overflow"),
    ("run:s3", "child_call:hub_step"), ("c-1:r1:p2", "child_call:other"),
])
async def test_a_child_call_s_skip_names_what_kind_of_child_it_is(org_id, call_ref, reason):
    caller = await _caller(org_id)
    assert call_reserve._allowance_skip(_call(org_id), caller, CallMeta(tags={}), call_ref,
                                        True) == reason


@pytest.mark.parametrize(("call_ref", "as_direct"), [
    ("c-1:r1", "eligible"), ("c-1:v:r2", "eligible"), ("c-1:r1:overflow", None),
])
async def test_a_routed_child_is_also_judged_as_a_direct_call(org_id, store, call_ref, as_direct):
    caller = await _caller(org_id)
    mk = _call(org_id, deferred=[], reserved_micro=600)
    assert call_reserve._as_direct(mk, caller, CallMeta(tags={}), call_ref, True) == as_direct


async def test_a_routed_child_judged_as_a_direct_call_keeps_every_other_rule(org_id, store):
    caller = await _caller(org_id)
    tagged = CallMeta(tags={"user": "u1"})
    assert call_reserve._as_direct(_call(org_id, deferred=[], reserved_micro=600), caller, tagged,
                                   "c-1:r1",
                                   True) == "tagged"
    assert call_reserve._as_direct(_call(org_id, deferred=[], reserved_micro=0), caller,
                                   CallMeta(tags={}),
                                   "c-1:r1", True) == "zero_price"


def test_a_routed_child_s_line_says_what_it_would_have_been_as_a_direct_call(
        monkeypatch, skip_lines):
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    clock = [1000.0]
    monkeypatch.setattr(call_reserve.time, "monotonic", lambda: clock[0])
    for held, as_direct in ((100, "eligible"), (100, "eligible"), (40, "tagged"), (0, "eligible")):
        call_reserve._note_allowance_skip(1, "child_call:routed", held, as_direct)
    _skipped(2, "tagged", 10)
    clock[0] += call_reserve._SKIP_LOG_EVERY_S
    _skipped(2, "tagged", 10)
    call_reserve._note_allowance_skip(1, "child_call:routed", 0, "eligible")
    assert skip_lines() == [
        _total("tagged", 1, 10, [[2, 1, 10]]),
        _total("child_call:routed", 4, 240, [[1, 4, 240]],
               as_direct={"eligible": [3, 200], "tagged": [1, 40]}),
    ], "a direct call's line carries no as_direct"


async def test_a_reserved_routed_child_counts_under_the_reason_it_would_have_as_a_direct_call(
        org_id, store, skip_lines):
    caller = await _caller(org_id)
    for call_ref, tags in (("c-1:r1", {}), ("c-2:r1", {"user": "u1"}), ("c-3:r1:p1", {})):
        mk = _call(org_id, deferred=[])
        await call_reserve._platform_reserve(mk, caller, CallMeta(tags=tags), call_ref,
                                             allow_allowance=True)
    routed, other = (call_reserve._skip_totals[reason]
                     for reason in ("child_call:routed", "child_call:other"))
    held = ledger.with_margin(600)
    assert routed["as_direct"] == {"eligible": [1, held], "tagged": [1, held]}
    assert other["calls"] == 1 and other["as_direct"] == {}


@pytest.fixture
def tagged_on(org_id, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_tagged_org_ids", [org_id])
    monkeypatch.setattr(get_settings(), "money_allowance_tagged_all_orgs", False)


async def _tag_meta(caller: Caller, tags: dict[str, str]) -> CallMeta:
    """The call's tags as the pre-flight pass leaves them."""
    async def body() -> bytes:
        return b""
    intake = await prepare_call_intake(
        meta=CallMeta(tags=tags), idempotency_header=None, method="GET", rest="", raw_query="",
        read_body=body, caller=caller, enforce_tag_budgets=call_reserve._enforce_tag_budgets,
        call_ref="intake")
    return intake.meta


async def test_a_tagged_call_no_budget_limits_takes_and_its_fold_writes_its_tag_rows(
        org_id, store, tagged_on):
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1", "feature": "find"})
    assert meta.tag_limited is False
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "tagged-1", allow_allowance=True)
    assert mk.allowance_epoch and await _per_call_holds(org_id) == []
    assert await call_settle._platform_settle(mk, 200, observed_override=450) == (450, 450)
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge))).scalar_one().meta["tags"] == meta.tags
    await _fold(org_id)
    async with session_maker() as db:
        rows = (await db.execute(select(TagSpend).order_by(TagSpend.dim))).scalars().all()
        entry = (await db.execute(select(LedgerEntry).where(
            LedgerEntry.call_id == "tagged-1", LedgerEntry.kind == "settle"))).scalar_one()
        day = ledger._day_start()
        by_tag = await ledger.spend_by_tag(db, org_id, "customer", day)
        calls = await ledger.calls_by_tag(db, org_id, "feature", day)
    assert [(r.dim, r.val, r.hold_id, r.amount_micro, r.settled) for r in rows] == [
        ("customer", "c1", "tagged-1", 450, True), ("feature", "find", "tagged-1", 450, True)]
    assert all(r.created_at == entry.created_at for r in rows)
    assert entry.meta["tags"] == meta.tags and entry.amount_micro == -450
    assert by_tag == {"c1": 450} and calls == {"find": 1}


async def test_a_budget_set_after_tagged_takes_counts_their_queued_charges(
        org_id, store, tagged_on, monkeypatch):
    caller = await _caller(org_id)
    for n in range(3):
        mk = _call(org_id)
        await call_reserve._platform_reserve(
            mk, caller, await _tag_meta(caller, {"customer": "c1"}), f"t-{n}",
            allow_allowance=True)
        assert mk.allowance_epoch
        await call_settle._platform_settle(mk, 200, observed_override=100)
    assert await _queued(org_id) == 3
    async with session_maker() as db:
        day = ledger._day_start()
        assert await ledger.tag_spent_since(db, org_id, "customer", "c1", day) == 300
        assert await ledger.tag_calls_since(db, org_id, "customer", "c1", day) == 3
        assert await ledger.tag_spent_since(db, org_id, "customer", "c2", day) == 0
        await db.execute(update(TagBudget).where(TagBudget.org_id == org_id).values(
            auto=False, calls_per_day=3))
        await db.commit()
    with pytest.raises(ReservationFailed) as refused:
        await _tag_meta(caller, {"customer": "c1"})
    assert refused.value.detail["error"] == "tag_call_cap_reached"
    await _fold(org_id)
    async with session_maker() as db:
        assert await ledger.tag_calls_since(db, org_id, "customer", "c1", day) == 3
        assert await ledger.tag_spent_since(db, org_id, "customer", "c1", day) == 300


async def test_a_charge_queued_before_the_day_counts_in_todays_tag_cap(
        org_id, store, tagged_on):
    caller = await _caller(org_id)
    mk = _call(org_id)
    await call_reserve._platform_reserve(
        mk, caller, await _tag_meta(caller, {"customer": "c1"}), "t-late", allow_allowance=True)
    assert mk.allowance_epoch
    await call_settle._platform_settle(mk, 200, observed_override=500)
    assert await _queued(org_id) == 1
    day = ledger._day_start()
    async with session_maker() as db:
        await db.execute(update(CallCharge).where(CallCharge.org_id == org_id).values(
            created_at=day - timedelta(seconds=1)))
        await db.commit()
        before = (await ledger.tag_spent_since(db, org_id, "customer", "c1", day),
                  await ledger.tag_calls_since(db, org_id, "customer", "c1", day))
    await _fold(org_id)
    async with session_maker() as db:
        after = (await ledger.tag_spent_since(db, org_id, "customer", "c1", day),
                 await ledger.tag_calls_since(db, org_id, "customer", "c1", day))
    assert before == after == (500, 1)


async def test_an_unbilled_tagged_take_writes_no_tag_rows(org_id, store, tagged_on):
    caller = await _caller(org_id)
    mk = _call(org_id)
    await call_reserve._platform_reserve(
        mk, caller, await _tag_meta(caller, {"customer": "c1"}), "tagged-1", allow_allowance=True)
    assert mk.allowance_epoch
    assert await call_settle._platform_settle(mk, 500) == (0, None)
    await _fold(org_id)
    async with session_maker() as db:
        assert (await db.execute(select(TagSpend))).scalars().all() == []


@pytest.mark.parametrize(("budget", "limited", "counted"), [
    ({"val": "c1", "daily_cap_micro": 10_000}, True, False),
    ({"val": "*", "monthly_cap_micro": 10_000}, True, False),
    ({"val": "c1", "calls_per_day": 5}, True, True),
    ({"val": "*", "calls_per_day": 0, "status": "active"}, True, True),
    ({"val": "c1", "auto": True}, False, False),
    ({"val": "c1"}, False, False),
    ({"val": "*", "calls_per_day": -1}, False, False),
])
async def test_only_a_tag_budget_that_counts_calls_keeps_the_call_on_its_own_hold(
        org_id, store, tagged_on, skip_lines, budget, limited, counted):
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="customer", **budget))
        await db.commit()
    caller = await _caller(org_id)
    if limited and budget.get("calls_per_day") == 0:
        with pytest.raises(ReservationFailed):
            await _tag_meta(caller, {"customer": "c1"})
        return
    meta = await _tag_meta(caller, {"customer": "c1"})
    assert (meta.tag_limited, meta.tag_counted) == (limited, counted)
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "c-1", allow_allowance=True)
    assert (mk.allowance_epoch is None) is counted
    assert await _per_call_holds(org_id) == (["c-1"] if counted else [])
    assert skip_lines() == ([_skip(org_id, "tag_budget", 1)] if counted else [])


async def test_a_spend_cap_refuses_a_take_that_would_pass_it(org_id, store, tagged_on, skip_lines):
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="customer", val="c1", daily_cap_micro=1_000))
        await db.commit()
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1"})
    first = _call(org_id)
    await call_reserve._platform_reserve(first, caller, meta, "c-1", allow_allowance=True)
    assert first.allowance_epoch
    await call_settle._platform_settle(first, 200, observed_override=600)
    second = _call(org_id)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(second, caller, meta, "c-2", allow_allowance=True)
    assert refused.value.detail["error"] == "tag_spend_cap_reached"
    assert refused.value.detail["spent_micro"] == 600
    assert second.allowance_epoch is None and await _per_call_holds(org_id) == []


async def test_a_spend_check_with_no_free_slot_keeps_the_call_on_its_hold(
        org_id, store, tagged_on, skip_lines, monkeypatch):
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="customer", val="c1", daily_cap_micro=10_000))
        await db.commit()
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1"})
    monkeypatch.setattr(call_reserve, "_TAG_SPEND_SLOTS", 0)
    monkeypatch.setattr(call_reserve, "_tag_spend_gate", None)
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "c-1", allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["c-1"]
    assert skip_lines() == [_skip(org_id, "tag_spend_busy", 1)]


async def test_a_spend_check_that_cannot_read_keeps_the_call_on_its_hold(
        org_id, store, tagged_on, skip_lines, monkeypatch):
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="customer", val="c1", daily_cap_micro=10_000))
        await db.commit()
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1"})
    real = ledger.tag_spent_since
    reads = []

    async def first_read_fails(*args, **kwargs):
        reads.append(1)
        if len(reads) == 1:
            raise RuntimeError("statement timeout")
        return await real(*args, **kwargs)
    monkeypatch.setattr(ledger, "tag_spent_since", first_read_fails)
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "c-1", allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["c-1"]
    assert skip_lines() == [_skip(org_id, "tag_spend_busy", 1)]
    assert call_reserve._tag_spend_slots()._value == call_reserve._TAG_SPEND_SLOTS


async def test_a_spend_check_whose_checkout_fails_keeps_the_call_on_its_hold(
        org_id, store, tagged_on, skip_lines, monkeypatch):
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="customer", val="c1", daily_cap_micro=10_000))
        await db.commit()
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1"})
    real = call_reserve.session_maker
    opened = []

    def checkout_times_out_once():
        opened.append(1)
        if len(opened) == 1:
            raise sqlalchemy.exc.TimeoutError("QueuePool limit reached")
        return real()
    monkeypatch.setattr(call_reserve, "session_maker", checkout_times_out_once)
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "c-1", allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["c-1"]
    assert skip_lines() == [_skip(org_id, "tag_spend_busy", 1)]
    assert call_reserve._tag_spend_slots()._value == call_reserve._TAG_SPEND_SLOTS


async def test_a_childs_pre_flight_overrides_what_its_parents_found(org_id, store, tagged_on):
    caller = await _caller(org_id)
    parent = await _tag_meta(caller, {"customer": "c1"})
    assert parent.tag_limited is False
    async with session_maker() as db:
        await db.execute(update(TagBudget).where(TagBudget.org_id == org_id).values(
            auto=False, daily_cap_micro=10_000))
        await db.commit()

    async def body() -> bytes:
        return b""
    child = (await prepare_call_intake(
        meta=parent, idempotency_header=None, method="GET", rest="", raw_query="",
        read_body=body, caller=caller, enforce_tag_budgets=call_reserve._enforce_tag_budgets,
        call_ref="intake:r1")).meta
    assert (child.tag_limited, child.tag_counted) == (True, False)


async def test_a_pinned_tokens_call_takes_and_its_charge_carries_the_pin(
        org_id, store, tagged_on, skip_lines):
    caller = await _caller(org_id)
    caller.membership.pinned_tags = {"customer": "c1"}
    meta = await _tag_meta(caller, {"customer": "c1"})
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "c-1", allow_allowance=True)
    assert mk.allowance_epoch and await _per_call_holds(org_id) == []
    assert skip_lines() == []
    await call_settle._platform_settle(mk, 200, observed_override=450)
    async with session_maker() as db:
        assert (await db.execute(select(CallCharge))).scalar_one().meta["tags"] == {"customer": "c1"}


async def test_a_tag_on_an_undeclared_key_is_never_limited(org_id, store, tagged_on):
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="workspace", val="*", daily_cap_micro=1))
        await db.commit()
    assert (await _tag_meta(await _caller(org_id), {"workspace": "w1"})).tag_limited is False


async def test_a_tagged_call_keeps_its_hold_until_its_team_is_switched_on(org_id, store, skip_lines):
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1"})
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, meta, "c-1", allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["c-1"]
    assert skip_lines() == [_skip(org_id, "tagged", 1)]
    assert call_reserve._direct_skip(_call(org_id, reserved_micro=600), caller,
                                     CallMeta(tags={"customer": "c1"}), True) == "tagged"


async def test_a_tagged_meta_never_judged_by_the_pre_flight_keeps_its_hold(
        org_id, store, tagged_on):
    caller = await _caller(org_id)
    assert call_reserve._direct_skip(_call(org_id, reserved_micro=600), caller,
                                     CallMeta(tags={"customer": "c1"}), True) == "tag_budget"


async def test_a_member_with_a_spend_limit_keeps_a_hold_of_their_own(org_id, store):
    caller = await _caller(org_id)
    caller.membership.role = "member"
    caller.membership.daily_spend_cap_micro = 5_000
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="c-1", allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["c-1"]


async def test_a_team_too_poor_for_a_chunk_is_served_by_the_exact_path(org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT + 1)
    caller, mk = await _caller(org_id), _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="c-1", allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["c-1"]
    assert await call_settle._platform_settle(mk, 200, observed_override=450) == (450, 450)
    assert await _state(org_id) == (GRANT - 450, 0)


async def test_a_refill_the_store_restarted_under_offers_nothing(org_id, store, monkeypatch):
    """The store restarts between the refill's commit and its publish. A freeze sent since the
    refill read the team's debts would be gone with the counter, so the money stays in the hold
    and the next refill, which reads the debts again, builds the counter."""
    refill = allowance.refill_allowance_in_transaction

    async def then_the_store_restarts(*args, **kwargs):
        result = await refill(*args, **kwargs)
        store.restart()
        return result

    monkeypatch.setattr(allowance, "refill_allowance_in_transaction", then_the_store_restarts)
    assert await runtime.take(org_id, 600) is None
    assert org_id not in store.counters
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK), "committed, and offered to no call"
    monkeypatch.setattr(allowance, "refill_allowance_in_transaction", refill)
    assert await runtime.take(org_id, 600)
    assert store.counters[org_id]["avail"] == CHUNK - 600
    assert await _state(org_id) == (GRANT - 2 * CHUNK, 2 * CHUNK)


async def test_a_hold_no_refill_can_rebuild_a_counter_for_keeps_its_deadline(
        org_id, store, monkeypatch):
    """The store restarted and all the team's credit is in its hold: no refill can add the
    chunk a new counter is built from. Trying must not move the hold's deadline on, or calls
    that keep arriving keep the sweep from ever returning the money."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    epoch = await runtime.take(org_id, 600)
    assert await _finish(org_id, "unbilled", epoch, 600, billable=False) == 0
    assert await _state(org_id) == (0, GRANT)
    async with session_maker() as db:
        stamped = next(h for h in await ledger.open_holds_of(db, org_id) if h.allowance).heartbeat_at
    store.restart()
    await runtime._refill(org_id, 0, 0)  # the refresh ahead of the deadline, which needs nothing
    for _ in range(3):
        monkeypatch.setattr(runtime, "_refused_until", {})
        assert await runtime.take(org_id, 600) is None
    async with session_maker() as db:
        hold = next(h for h in await ledger.open_holds_of(db, org_id) if h.allowance)
        assert hold.heartbeat_at == stamped
    await _age_heartbeat(org_id, 3600)
    assert await allowance_sweep.sweep_once(session_maker) == 1
    assert await _state(org_id) == (GRANT, 0)


# ---- the idle sweep ----------------------------------------------------------------------------
async def _age_heartbeat(org_id: int, seconds: float) -> None:
    async with session_maker() as db:
        await db.execute(update(Hold).where(Hold.org_id == org_id, Hold.allowance.is_(True)).values(
            heartbeat_at=ledger._now() - timedelta(seconds=seconds)))
        await db.commit()


async def test_the_sweep_returns_an_idle_allowance_with_what_a_lost_take_left_in_it(org_id, store):
    epoch = await runtime.take(org_id, 600)
    await runtime.take(org_id, 700)  # a call that crashed: never finished
    await _finish(org_id, "call-1", epoch, 600, billable=True, actual_micro=450)
    assert await allowance_sweep.sweep_once(session_maker) == 0, "refilled a moment ago"
    await _age_heartbeat(org_id, allowance_sweep.idle_after_s() - 5)
    assert await allowance_sweep.sweep_once(session_maker) == 0
    await _age_heartbeat(org_id, allowance_sweep.idle_after_s() + 5)
    assert await allowance_sweep.sweep_once(session_maker) == 1
    assert await _state(org_id) == (GRANT - 450, 0)
    assert (store.counters[org_id]["epoch"], store.counters[org_id]["avail"]) == (epoch + 1, 0)
    assert await allowance_sweep.sweep_once(session_maker) == 0
    new_epoch = await runtime.take(org_id, 600)
    assert new_epoch > epoch and await _state(org_id) == (GRANT - 450 - CHUNK, CHUNK)


async def test_the_sweep_trusts_the_deadline_on_the_hold_not_its_own_settings(
        org_id, store, monkeypatch):
    """A refill published a long window; a process with a shorter one configured then sweeps.
    Calls are still being admitted, so the hold must stay."""
    monkeypatch.setattr(get_settings(), "money_allowance_fresh_s", 3_600)
    await runtime.take(org_id, 100)
    monkeypatch.setattr(get_settings(), "money_allowance_fresh_s", 1)
    now = ledger._now()
    monkeypatch.setattr(allowance_sweep, "utcnow_naive", lambda: now + timedelta(seconds=1_800))
    assert await allowance_sweep.sweep_once(session_maker) == 0
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)
    await runtime.take(org_id, 100)  # this refill has the shorter window; the hold keeps the later
    assert await allowance_sweep.sweep_once(session_maker) == 0
    monkeypatch.setattr(allowance_sweep, "utcnow_naive", lambda: now + timedelta(
        seconds=3_600 + allowance_sweep.idle_after_s() + 5))
    assert await allowance_sweep.sweep_once(session_maker) == 1


@pytest.mark.parametrize("row_locks", [False, True])
async def test_without_a_lease_the_sweep_writes_money_only_where_rows_lock(
        org_id, store, monkeypatch, row_locks):
    """The store cannot answer, so no process can take the team's lease. PostgreSQL still makes
    two sweeps wait on the hold's row; SQLite does not, and there the write is put off."""
    epoch = await runtime.take(org_id, 600)
    await _finish(org_id, "call-1", epoch, 600, billable=True, actual_micro=450)
    async with session_maker() as db:
        await db.execute(update(CallCharge).values(created_at=ledger._now() - timedelta(hours=1)))
        await db.commit()
    await _age_heartbeat(org_id, allowance_sweep.idle_after_s() + 5)
    store.lease_answer = "unavailable"
    monkeypatch.setattr(allowance_sweep, "_row_locks", lambda: row_locks)
    assert await allowance_sweep.fold_queued_once(session_maker) == (1 if row_locks else 0)
    assert await allowance_sweep.sweep_once(session_maker) == (1 if row_locks else 0)
    assert await _state(org_id) == ((GRANT - 450, 0) if row_locks else (GRANT - CHUNK, CHUNK))


async def test_one_team_failing_to_close_does_not_stop_the_sweep(org_id, store, monkeypatch):
    await runtime.take(org_id, 600)
    await _age_heartbeat(org_id, allowance_sweep.idle_after_s() + 5)

    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(allowance, "close_stale_allowance_in_transaction", broken)
    assert await allowance_sweep.sweep_once(session_maker) == 0
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)


async def test_a_refill_published_late_admits_no_call_past_what_its_stamp_covers(
        org_id, store, monkeypatch):
    """The process stalls between the refill's commit and its publish. The sweep judges the
    hold by the stamp, so the publish must not open a fresh window from the moment it lands."""
    add = store.allowance_add

    async def late(org, epoch, amount, *, until_ms, **kwargs):
        fresh_ms = get_settings().money_allowance_fresh_s * 1000
        return await add(org, epoch, amount, until_ms=until_ms - fresh_ms - 1, **kwargs)

    monkeypatch.setattr(store, "allowance_add", late)  # as if published a whole window late
    assert await runtime.take(org_id, 600) is None
    assert store.counters[org_id]["avail"] == CHUNK, "the money is there; no call may take it"
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK)


# ---- who may let calls spend again after an overrun ---------------------------------------------
async def test_a_refill_that_committed_before_an_overrun_cannot_lift_its_freeze(
        org_id, store, monkeypatch):
    """A refill commits, and before it publishes, a call ends with an overrun and freezes the
    counter. The refill read the balance without that charge, so its publish may not thaw."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", 1_000)
    in_flight = await runtime.take(org_id, 600)
    await _occupy_the_rest_of_the_balance(org_id)
    store.expire()
    add = store.allowance_add

    told, published = [], []

    async def overrun_lands_first(*args, **kwargs):
        monkeypatch.setattr(store, "allowance_add", add)
        told.append(await _finish(org_id, "over", in_flight, 600, billable=True,
                                  actual_micro=1_500))
        published.append(await add(*args, **kwargs))
        return published[-1]

    monkeypatch.setattr(store, "allowance_add", overrun_lands_first)
    assert await runtime.take(org_id, 100) is None, "published, but still frozen"
    assert told == [1_500] and published == [400], "the refill did publish"
    counter = store.counters[org_id]
    assert counter["frozen"] >= 1 and counter["thawed"] == 0, "and thawed nothing it had not read"
    assert await runtime.take(org_id, 100) is None, "the next refill sees the team overdrawn"
    balance, hold = await _state(org_id)
    assert balance < 0 and hold == 0 and store.counters[org_id]["avail"] == 0


async def test_a_frozen_counter_is_reopened_only_after_the_whole_queue_is_applied(
        org_id, store, monkeypatch):
    """More is queued than one batch, and the charge that froze the counter is in a later
    batch. A refill that applied one batch would read a balance without it."""
    monkeypatch.setattr(allowance, "FOLD_BATCH", 2)
    async with session_maker() as db:
        await allowance.refill_allowance_in_transaction(db, org_id, 1_000)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{index}", org_id, "e", 10, reserved_micro=10)
            for index in range(5)] + [
            allowance.Charge("zz-overrun", org_id, "e", GRANT * 2, reserved_micro=10)])
        await db.commit()
    await store.allowance_freeze(org_id)
    assert await runtime.take(org_id, 100) is None
    assert await _queued(org_id) == 0, "every queued charge was applied before deciding"
    balance, _ = await _state(org_id)
    assert balance < 0


async def test_a_call_finishing_beside_an_overrun_is_told_what_the_ledger_took(
        org_id, store, monkeypatch):
    """Two calls set aside 3M and 2M of a team's 5M. The first costs all 5M. The second costs
    exactly what it set aside, but there is no credit left for it: its settle entry is 0."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    first = await runtime.take(org_id, 3_000_000)
    second = await runtime.take(org_id, 2_000_000)
    assert await _finish(org_id, "first", first, 3_000_000, billable=True,
                         actual_micro=GRANT) == GRANT
    assert await _finish(org_id, "second", second, 2_000_000, billable=True) == 0
    async with session_maker() as db:
        entries = {e.call_id: e for e in await ledger.entries_of(db, org_id) if e.kind == "settle"}
    assert entries["second"].amount_micro == 0
    assert entries["second"].meta["block_shortfall_micro"] == 2_000_000


async def test_a_call_beside_an_overrun_reads_the_ledger_even_once_the_freeze_is_lifted(
        org_id, store, monkeypatch):
    """The same two calls, written in one batch. A refill folds both and lifts the freeze
    before the second call is told its charge is written, so the counter no longer says that
    the team's credit ran short. The writer does: the second call still answers 0."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    first = await runtime.take(org_id, 3_000_000)
    second = await runtime.take(org_id, 2_000_000)
    freeze = store.allowance_freeze

    async def frozen_then_lifted(org, **kwargs):
        frozen = await freeze(org, **kwargs)
        store.counters[org]["thawed"] = frozen
        return frozen

    monkeypatch.setattr(store, "allowance_freeze", frozen_then_lifted)
    told = await asyncio.gather(
        _finish(org_id, "first", first, 3_000_000, billable=True, actual_micro=GRANT),
        _finish(org_id, "second", second, 2_000_000, billable=True))
    counter = store.counters[org_id]
    assert counter["frozen"] == counter["thawed"], "nothing in the counter says to look"
    assert told == [GRANT, 0]


async def test_a_call_waits_for_another_process_to_apply_its_charge(org_id, store, monkeypatch):
    """The team's lease is held elsewhere, so this process cannot fold. Whoever holds it is
    folding; the call waits for its settle entry instead of answering with the charge."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    first = await runtime.take(org_id, 3_000_000)
    second = await runtime.take(org_id, 2_000_000)
    await _finish(org_id, "first", first, 3_000_000, billable=True, actual_micro=GRANT)
    store.leases[runtime.money_key(org_id)] = "another-process"
    real_sleep, waits = asyncio.sleep, []

    async def other_process_folds(delay):
        waits.append(delay)
        if len(waits) == 3:
            await _fold(org_id)
        await real_sleep(0)

    monkeypatch.setattr(runtime.asyncio, "sleep", other_process_folds)
    assert await _finish(org_id, "second", second, 2_000_000, billable=True) == 0


async def test_a_calls_fold_caps_its_wait_for_row_locks_and_then_answers_the_charge(
        org_id, store, monkeypatch):
    """The call holds a connection while it folds. Rows another session keeps locked end the
    fold at the cap, and the call answers with its charge instead of folding again."""
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id, "e", 400, reserved_micro=400)])
        await db.commit()
    capped, folds = [], []

    async def cap(db):
        capped.append(True)

    async def locked(db, org, **kwargs):
        folds.append(org)
        raise DBAPIError("SELECT", None, Exception("canceling statement due to lock timeout"))

    monkeypatch.setattr(runtime, "bound_lock_wait", cap)
    monkeypatch.setattr(allowance, "fold_charges_in_transaction", locked)
    assert await runtime._settled(org_id, "queued", 400) == 400
    assert capped == [True] and folds == [org_id], "one capped fold, not a retry loop"
    assert await _queued(org_id) == 1, "left for the background fold"


@pytest.mark.parametrize("pruned", [False, True], ids=["kept", "pruned_during_the_lease_wait"])
async def test_calls_of_one_team_in_one_process_fold_one_at_a_time(
        org_id, store, monkeypatch, pruned):
    """Many calls of a busy team ask for their settle entries at once. One folds; until it is
    done the others neither read the ledger nor take a connection, then each reads what it
    wrote. Also when the team's idle lock is pruned while the first call waits for the lease:
    the lock it then takes must be the one the others test."""
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"call-{index}", org_id, "e", 10, reserved_micro=10)
            for index in range(8)])
        await db.commit()
    fold, settled_micro, acquire = (allowance.fold_charges_in_transaction,
                                    allowance.settled_micro, store.acquire_lease)
    paused, resume, reads, sessions = asyncio.Event(), asyncio.Event(), [], []

    async def first_fold_waits(db, org, **kwargs):
        if not paused.is_set():
            paused.set()
            await resume.wait()
        return await fold(db, org, **kwargs)

    async def counted_read(db, org, call_id):
        reads.append(call_id)
        return await settled_micro(db, org, call_id)

    def counted_session():
        sessions.append(True)
        return session_maker()

    async def lease_after_a_prune(*args, **kwargs):
        if pruned:
            runtime._prune()
        return await acquire(*args, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", first_fold_waits)
    monkeypatch.setattr(allowance, "settled_micro", counted_read)
    monkeypatch.setattr(runtime, "session_maker", counted_session)
    monkeypatch.setattr(store, "acquire_lease", lease_after_a_prune)
    calls = [asyncio.create_task(runtime._settled(org_id, f"call-{index}", 99))
             for index in range(8)]
    await paused.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    assert reads == [] and sessions == [True], "only the folding call holds a connection"
    resume.set()
    told = await asyncio.gather(*calls)
    assert told == [10] * 8, "each read its own settle entry, not the 99 it would fall back to"
    assert await _queued(org_id) == 0


async def test_a_call_told_the_lease_is_busy_by_its_own_process_waits_without_reading(
        org_id, store, monkeypatch):
    """Eight calls ask the store for the team's lease at once. The first gets it; the store tells
    the others it is taken only after the first has begun folding. Their own process holds it,
    so they wait for that fold instead of reading the ledger as if another process had it."""
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"call-{index}", org_id, "e", 10, reserved_micro=10)
            for index in range(8)])
        await db.commit()
    fold, settled_micro, acquire = (allowance.fold_charges_in_transaction,
                                    allowance.settled_micro, store.acquire_lease)
    folding, resume, reads, asked = asyncio.Event(), asyncio.Event(), [], []

    async def first_fold_waits(db, org, **kwargs):
        if not folding.is_set():
            folding.set()
            await resume.wait()
        return await fold(db, org, **kwargs)

    async def counted_read(db, org, call_id):
        reads.append(call_id)
        return await settled_micro(db, org, call_id)

    all_asked = asyncio.Event()

    async def busy_once_the_first_folds(*args, **kwargs):
        asked.append(True)
        if len(asked) == 8:
            all_asked.set()
        if len(asked) == 1:
            await all_asked.wait()
            return await acquire(*args, **kwargs)
        await folding.wait()
        return "busy" if not resume.is_set() else await acquire(*args, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", first_fold_waits)
    monkeypatch.setattr(allowance, "settled_micro", counted_read)
    monkeypatch.setattr(store, "acquire_lease", busy_once_the_first_folds)
    calls = [asyncio.create_task(runtime._settled(org_id, f"call-{index}", 99))
             for index in range(8)]
    await folding.wait()
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(asked) == 8 and reads == []
    resume.set()
    assert await asyncio.gather(*calls) == [10] * 8


async def test_a_fold_cancelled_while_the_store_grants_its_lease_leaves_no_lease_behind(
        org_id, store, monkeypatch):
    """The store sets the lease, and the fold is cancelled before its answer arrives. The lease
    is the fold's token, and it is given back, without the fold waiting for the store."""
    acquire, granted = store.acquire_lease, asyncio.Event()

    async def granted_then_slow(*args, **kwargs):
        answer = await acquire(*args, **kwargs)
        granted.set()
        await asyncio.sleep(5)
        return answer

    release = store.release_lease

    async def slow_release(*args, **kwargs):
        await asyncio.sleep(0.65)
        return await release(*args, **kwargs)

    monkeypatch.setattr(store, "acquire_lease", granted_then_slow)
    monkeypatch.setattr(store, "release_lease", slow_release)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await runtime._fold_backlog(org_id, [runtime._BACKLOG_BATCHES])
    assert time.monotonic() - started < 0.4, "the fold does not wait for the release"
    assert granted.is_set()
    await _lease_releases_done()
    assert runtime.money_key(org_id) not in store.leases


async def test_a_call_answers_from_the_first_batch_that_wrote_its_entry(org_id, store, monkeypatch):
    """The queue is longer than a batch and the call's charge is in the first one. It reads its
    entry after that batch commits, rather than folding on and answering with its charge when
    a slower second batch runs past the deadline."""
    monkeypatch.setattr(runtime, "_BACKLOG_FOLD", 2)
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.3)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{index}", org_id, "e", 10, reserved_micro=10)
            for index in range(4)])
        await db.commit()
    fold, batches = allowance.fold_charges_in_transaction, []

    async def second_batch_is_slow(db, org, **kwargs):
        batches.append(True)
        if len(batches) > 1:
            await asyncio.sleep(5)
        return await fold(db, org, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", second_batch_is_slow)
    async with session_maker() as db:
        first = set((await db.execute(select(CallCharge.call_id).where(
            CallCharge.org_id == org_id).limit(2))).scalars())
    call_id = sorted(first)[0]
    assert await runtime._settled(org_id, call_id, 99) == 10
    assert batches == [True]


async def test_a_call_reads_no_ledger_once_its_deadline_has_passed(org_id, store, monkeypatch):
    """The fold fails and its session is still closing when the deadline passes; the money
    session re-raises the fold's own error. Whatever the fold does, the call opens no ledger
    read after its deadline, and answers by then."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.1)
    reads, started = [], time.monotonic()

    async def fails_past_the_deadline(db, org, **kwargs):
        await asyncio.sleep(0.15)
        raise RuntimeError("database fault")

    async def counted_read(db, org, call_id):
        reads.append(time.monotonic() - started)
        return None

    @contextlib.asynccontextmanager
    async def absorbs_the_cancel(db):
        try:
            yield db
        except asyncio.CancelledError:
            raise RuntimeError("database fault") from None
        finally:
            await db.close()

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", fails_past_the_deadline)
    monkeypatch.setattr(allowance, "settled_micro", counted_read)
    monkeypatch.setattr(runtime, "money_session", absorbs_the_cancel)
    assert await runtime._settled(org_id, "queued", 400) == 400
    assert time.monotonic() - started < 0.15
    assert all(at < 0.1 for at in reads)
    await _background_done()


async def test_a_slow_lease_release_neither_holds_the_call_nor_loses_its_answer(
        org_id, store, monkeypatch):
    """The batch with the call's charge has committed, and the store is slow to take the lease
    back. The call answers with what the ledger took, within its deadline, and the lease is
    still given back after the call has gone."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.2)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id, "e", 10, reserved_micro=10)])
        await db.commit()
    release = store.release_lease

    async def slow_release(*args, **kwargs):
        await asyncio.sleep(0.5)
        return await release(*args, **kwargs)

    monkeypatch.setattr(store, "release_lease", slow_release)
    started = time.monotonic()
    assert await runtime._settled(org_id, "queued", 99) == 10
    assert time.monotonic() - started < 0.4
    assert runtime.money_key(org_id) in store.leases, "still being given back"
    await _background_done()
    assert runtime.money_key(org_id) not in store.leases


async def test_a_call_past_its_deadline_inside_the_fold_does_not_wait_for_the_release(
        org_id, store, monkeypatch):
    """The deadline passes while the fold waits for the database, holding the lease. The call
    returns then, not once the store has also taken the lease back."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.2)

    async def waits_for_a_connection(*args, **kwargs):
        await asyncio.sleep(0.5)

    release = store.release_lease

    async def slow_release(*args, **kwargs):
        await asyncio.sleep(0.65)
        return await release(*args, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", waits_for_a_connection)
    monkeypatch.setattr(store, "release_lease", slow_release)
    started = time.monotonic()
    assert await runtime._settled(org_id, "queued", 400) == 400
    assert time.monotonic() - started < 0.4
    await _background_done()
    assert runtime.money_key(org_id) not in store.leases


async def test_a_call_reads_its_entry_once_per_batch_and_once_at_the_end(org_id, store, monkeypatch):
    """Each batch looks for the call's entry in its own transaction. A miss there needs no
    second session for the same question; only the last look, once the call stops folding,
    takes one."""
    monkeypatch.setattr(runtime, "_BACKLOG_FOLD", 2)
    monkeypatch.setattr(runtime, "_BACKLOG_BATCHES", 3)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{index}", org_id, "e", 10, reserved_micro=10)
            for index in range(8)])
        await db.commit()
    settled_micro, reads = allowance.settled_micro, []

    async def counted_read(db, org, call_id):
        reads.append(call_id)
        return await settled_micro(db, org, call_id)

    monkeypatch.setattr(allowance, "settled_micro", counted_read)
    assert await runtime._settled(org_id, "not-queued", 99) == 99
    assert len(reads) == 3 + 1


async def test_a_call_keeps_time_to_read_an_entry_another_process_wrote(org_id, store, monkeypatch):
    """The first batch misses the call's charge. Another process then settles it, and the next
    lease takes nearly the whole deadline to come. The call still reads its entry in the time
    it kept for that, and answers with what the ledger took."""
    monkeypatch.setattr(runtime, "_BACKLOG_FOLD", 2)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{index}", org_id, "e", 10, reserved_micro=10)
            for index in range(4)])
        await db.commit()
    acquire, asked = store.acquire_lease, []

    async def settled_elsewhere_then_slow(*args, **kwargs):
        asked.append(True)
        if len(asked) == 2:
            async with session_maker() as db:
                db.add(LedgerEntry(id=uuid4().hex, org_id=org_id, kind="settle", amount_micro=0,
                                   call_id="elsewhere", endpoint_id="e"))
                await db.commit()
            await asyncio.sleep(5)
        return await acquire(*args, **kwargs)

    monkeypatch.setattr(store, "acquire_lease", settled_elsewhere_then_slow)
    started = time.monotonic()
    assert await runtime._settled(org_id, "elsewhere", 2_000_000) == 0
    assert time.monotonic() - started < runtime._SETTLED_WAIT_S + 0.2


async def test_a_call_answers_on_time_while_the_teams_admission_is_slow_to_give_back(
        org_id, store, monkeypatch):
    """The deadline passes while the fold waits for the database, and leaving money admission
    then waits on the store. The call answers at its deadline; the fold finishes behind it,
    giving back the admission, then the lease and the team's lock, in that order."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.2)
    admit, order = runtime.money_admission.admit, []

    @contextlib.asynccontextmanager
    async def slow_to_give_back(org_ids, *args, operation, **kwargs):
        async with admit(org_ids, *args, operation=operation, **kwargs):
            yield
        if operation == "close" and list(org_ids) == [org_id]:
            await asyncio.sleep(0.65)
            order.append("admission")

    async def waits_for_a_connection(*args, **kwargs):
        await asyncio.sleep(0.3)
        return allowance.Folded()

    release = store.release_lease

    async def recorded_release(key, token):
        if key == runtime.money_key(org_id):
            order.append("lease")
        return await release(key, token)

    monkeypatch.setattr(runtime.money_admission, "admit", slow_to_give_back)
    monkeypatch.setattr(allowance, "fold_charges_in_transaction", waits_for_a_connection)
    monkeypatch.setattr(store, "release_lease", recorded_release)
    started = time.monotonic()
    assert await runtime._settled(org_id, "queued", 400) == 400
    assert time.monotonic() - started < 0.3
    await _background_done()
    assert order == ["admission", "lease"]
    assert not runtime.money_lock(org_id).locked()


async def test_a_fold_that_commits_during_the_last_look_still_gives_the_answer(
        org_id, store, monkeypatch):
    """The fold with the call's charge runs past the folding time; the last read finds no
    entry yet, and the fold commits before the deadline. The call answers with what the
    ledger took, not with its charge."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 60.0)     # the deadline never comes first
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id, "e", 10, reserved_micro=10)])
        await db.commit()
    folding, reads, looked = [], [], asyncio.Event()
    timeout_at, read, fold = asyncio.timeout_at, runtime._read_settled, allowance.fold_charges_in_transaction

    def call_timeout_at(when):
        timeout = timeout_at(when)
        if asyncio.current_task() is call:
            folding.append(timeout)                           # the first one bounds the folding
        return timeout

    async def last_read(org, call_id):
        settled = await read(org, call_id)
        reads.append(settled)
        looked.set()
        return settled

    async def commits_after_the_folding_time(db, org, **kwargs):
        folding[0].reschedule(asyncio.get_running_loop().time())   # the folding time is up
        await looked.wait()
        return await fold(db, org, **kwargs)

    monkeypatch.setattr(asyncio, "timeout_at", call_timeout_at)
    monkeypatch.setattr(runtime, "_read_settled", last_read)
    monkeypatch.setattr(allowance, "fold_charges_in_transaction", commits_after_the_folding_time)
    call = asyncio.create_task(runtime._settled(org_id, "queued", 99))
    assert await call == 10
    assert reads[0] is None, "the last read came before the fold committed"
    await _background_done()


async def test_a_fold_still_waiting_for_a_connection_gives_up_at_the_deadline(
        org_id, store, monkeypatch):
    """The pool is full: the fold waits for a connection past the call's deadline. It then gives
    up instead of taking a connection after the call has gone, ahead of calls waiting now, and
    gives the team's lease back."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.2)
    pool_full, connected = asyncio.Event(), []
    money_session = runtime.money_session

    @contextlib.asynccontextmanager
    async def full_pool(db):
        await pool_full.wait()
        connected.append(True)
        async with money_session(db) as session:
            yield session

    monkeypatch.setattr(runtime, "money_session", full_pool)
    try:
        assert await runtime._settled(org_id, "queued", 400) == 400
        await asyncio.sleep(0.05)
        loop = asyncio.get_running_loop()
        assert not [task for task in runtime._background_folds if task.get_loop() is loop]
    finally:
        # A fold still waiting would otherwise hold the store fixture's teardown forever.
        pool_full.set()
    await _background_done()
    assert connected == [] and runtime.money_key(org_id) not in store.leases


async def test_a_call_waiting_on_its_teams_fold_reads_what_that_fold_committed(
        org_id, store, monkeypatch):
    """Two calls of a team. The first folds both charges and commits after the folding time; the
    second only waited for it. The second still answers with what the ledger took for it."""
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 60.0)     # the deadlines never come first
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(name, org_id, "e", 10, reserved_micro=10) for name in ("a", "b")])
        await db.commit()
    folding: dict[asyncio.Task, asyncio.Timeout] = {}
    reads: list[int | None] = []
    first_folds, second_waits, second_looked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    timeout_at, read, ended = asyncio.timeout_at, runtime._read_settled, runtime._team_session_ended
    fold = allowance.fold_charges_in_transaction

    def call_timeout_at(when):
        timeout = timeout_at(when)
        folding.setdefault(asyncio.current_task(), timeout)  # a call's first bounds its folding
        return timeout

    async def waits_for_the_team(org):
        if asyncio.current_task() is second:
            second_waits.set()
        await ended(org)

    async def last_read(org, call_id):
        settled = await read(org, call_id)
        if call_id == "b":
            reads.append(settled)
            second_looked.set()
        return settled

    async def commits_after_the_folding_time(db, org, **kwargs):
        first_folds.set()
        await second_waits.wait()
        now = asyncio.get_running_loop().time()
        for call in (first, second):
            folding[call].reschedule(now)                     # both folding times are up
        await second_looked.wait()
        return await fold(db, org, **kwargs)

    monkeypatch.setattr(asyncio, "timeout_at", call_timeout_at)
    monkeypatch.setattr(runtime, "_team_session_ended", waits_for_the_team)
    monkeypatch.setattr(runtime, "_read_settled", last_read)
    monkeypatch.setattr(allowance, "fold_charges_in_transaction", commits_after_the_folding_time)
    first = asyncio.create_task(runtime._settled(org_id, "a", 99))
    await first_folds.wait()
    second = asyncio.create_task(runtime._settled(org_id, "b", 99))
    assert await second == 10
    assert await first == 10
    assert reads[0] is None, "the second call last looked before the fold committed"
    await _background_done()


async def test_a_failed_last_read_still_takes_the_answer_of_a_fold_still_running(
        org_id, store, monkeypatch):
    """The call's last read fails while its fold, on a connection of its own, is about to
    commit. The call takes that fold's answer instead of giving up with its charge."""
    # Folding stops at 0.8 s; the fold below commits at about 0.85 s, the deadline is 1 s.
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 1.0)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id, "e", 10, reserved_micro=10)])
        await db.commit()
    fold = allowance.fold_charges_in_transaction

    async def commits_after_the_folding_time(db, org, **kwargs):
        await asyncio.sleep(0.78)
        return await fold(db, org, **kwargs)

    async def read_fails(org, call_id):
        raise DBAPIError("SELECT", None, Exception("server closed the connection"))

    logged = []
    monkeypatch.setattr(allowance, "fold_charges_in_transaction", commits_after_the_folding_time)
    monkeypatch.setattr(runtime, "_read_settled", read_fails)
    # Rendering the traceback takes long enough to make the timing depend on the terminal.
    monkeypatch.setattr(runtime.log, "error", lambda *args, **kwargs: logged.append(args[0]))
    assert await runtime._settled(org_id, "queued", 2_000_000) == 10
    assert logged, "the failed read is logged"


@pytest.mark.parametrize("slow", ["fold", "read"])
async def test_a_call_waits_for_its_settle_entry_no_longer_than_its_deadline(
        org_id, store, monkeypatch, slow):
    """A full pool makes the fold's or the read's connection slow to come. Both share the
    call's one deadline, so the call answers with its charge once it has passed."""
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id, "e", 400, reserved_micro=400)])
        await db.commit()

    async def stuck(*args, **kwargs):
        await asyncio.sleep(5)

    target = "fold_charges_in_transaction" if slow == "fold" else "settled_micro"
    monkeypatch.setattr(allowance, target, stuck)
    monkeypatch.setattr(runtime, "_SETTLED_WAIT_S", 0.2)
    started = time.monotonic()
    assert await runtime._settled(org_id, "queued", 400) == 400
    assert time.monotonic() - started < 1


async def test_a_call_folds_no_more_batches_than_its_budget_across_retries(
        org_id, store, monkeypatch):
    """Another process takes the team's lease between two of this call's batches. The call
    comes back to fold after it, but with the batches it has left, not a fresh budget."""
    monkeypatch.setattr(runtime, "_BACKLOG_FOLD", 2)
    monkeypatch.setattr(runtime, "_BACKLOG_BATCHES", 3)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{index:02}", org_id, "e", 10, reserved_micro=10)
            for index in range(20)])
        await db.commit()
    acquire, asked = store.acquire_lease, []

    async def busy_once(*args, **kwargs):
        asked.append(True)
        if len(asked) == 3:
            return "held"
        return await acquire(*args, **kwargs)

    monkeypatch.setattr(store, "acquire_lease", busy_once)
    await runtime._settled(org_id, "not-queued", 10)
    assert len(asked) > 3, "the call came back after the other process"
    assert await _queued(org_id) == 20 - 3 * 2


@pytest.mark.usefixtures("uncovered")
async def test_an_overrun_written_late_freezes_the_counter_when_it_lands(org_id, store, monkeypatch):
    """The charge was not in the database when its call ended, so a refill since then could not
    have applied it. Landing must freeze again."""
    write, down = runtime._ChargeWriter._write, [True]

    async def maybe(rows, **kwargs):
        if down[0]:
            raise ConnectionError("database down")
        return await write(rows, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(maybe))
    epoch = await runtime.take(org_id, 600)
    real_sleep = asyncio.sleep

    async def retry_waits(delay):
        await real_sleep(0 if delay < 1 else 0.02)

    monkeypatch.setattr(runtime.asyncio, "sleep", retry_waits)
    assert await _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900) == 900
    counter = store.counters[org_id]
    assert counter.get("frozen", 0) == 0, "not frozen for a charge no refill could apply yet"
    down[0] = False
    await runtime._charges._retry_task
    assert counter["frozen"] == 1 and await _queued(org_id) == 1


@pytest.mark.usefixtures("uncovered")
async def test_a_call_cancelled_while_its_charge_is_written_still_freezes_for_its_overrun(
        org_id, store, monkeypatch):
    """The request goes away after its charge is queued. The writer commits the charge, and the
    freeze must not depend on the request still being there."""
    monkeypatch.setattr(get_settings(), "money_allowance_linger_ms", 30)
    epoch = await runtime.take(org_id, 600)
    request = asyncio.create_task(
        _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900))
    await asyncio.sleep(0.005)
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    await runtime._charges._task
    counter = store.counters[org_id]
    assert await _queued(org_id) == 1 and counter["frozen"] == 1
    assert await runtime.take(org_id, 100) == epoch, "a refill after the commit applies it"
    assert await _queued(org_id) == 0 and counter["thawed"] == 1


@pytest.mark.usefixtures("uncovered")
async def test_a_refill_between_an_overruns_end_and_its_commit_does_not_leave_it_ungated(
        org_id, store, monkeypatch):
    """The call has ended; its charge is not in the database yet. A refill now cannot see the
    charge and must not be what decides. The freeze comes with the commit, after it."""
    ended, refilled = asyncio.Event(), asyncio.Event()
    write_team = runtime._ChargeWriter._write_team

    async def writes_after_the_refill(org, rows, again):
        ended.set()
        await refilled.wait()
        return await write_team(org, rows, again)

    monkeypatch.setattr(runtime._ChargeWriter, "_write_team", staticmethod(writes_after_the_refill))
    epoch = await runtime.take(org_id, 600)
    request = asyncio.create_task(
        _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900))
    await ended.wait()
    store.expire()
    assert await runtime.take(org_id, 100) == epoch, "nothing is known yet: an ordinary refill"
    refilled.set()
    assert await request == 900
    counter = store.counters[org_id]
    assert counter["frozen"] == 1 and counter["thawed"] == 0, "frozen by the commit, not thawed"
    assert await runtime.take(org_id, 100) == epoch
    assert counter["thawed"] == 1 and await _queued(org_id) == 0


@pytest.mark.usefixtures("uncovered")
async def test_a_committed_overrun_whose_freeze_does_not_reach_the_store_is_gone_through_again(
        org_id, store, monkeypatch):
    freeze, calls = store.allowance_freeze, []

    async def flaky(org, **kwargs):
        calls.append(org)
        return None if len(calls) <= 2 else await freeze(org, **kwargs)

    monkeypatch.setattr(store, "allowance_freeze", flaky)
    epoch = await runtime.take(org_id, 600)
    await _instantly(monkeypatch)
    assert await _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900) == 900
    assert runtime._charges.behind(), "the write and its one retry both lacked the freeze"
    await runtime._charges._retry_task
    assert store.counters[org_id]["frozen"] == 1 and not runtime._charges.behind()
    assert runtime._charges.owed == 0 and len(calls) == 3


@pytest.mark.usefixtures("uncovered")
async def test_a_settlement_outside_the_allowance_that_overran_freezes_the_counter(
        org_id, store, monkeypatch):
    """A tagged call keeps its own hold. It costs more than the hold and may have used the
    team's last credit; calls admitted from the counter would not meet the balance gate."""
    caller = await _caller(org_id)
    epoch = await runtime.take(org_id, 100)
    for call_ref, cost, frozen in (("tagged-ok", 450, 0), ("tagged-over", 900, 1)):
        mk = _call(org_id)
        await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), call_ref)
        assert mk.allowance_epoch is None
        assert await call_settle._platform_settle(mk, 200, observed_override=cost) == (cost, cost)
        assert store.counters[org_id].get("frozen", 0) == frozen
    assert await runtime.take(org_id, 100) == epoch, "a refill read the balance and reopened it"
    # The hold decides, not this process's list: another process may still list the team.
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="unlisted-over")
    await call_settle._platform_settle(mk, 200, observed_override=900)
    assert store.counters[org_id]["frozen"] == 2
    async with session_maker() as db:
        await allowance.close_allowance_in_transaction(db, org_id, reason="test")
        await db.commit()
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, call_ref="no-hold-over")
    await call_settle._platform_settle(mk, 200, observed_override=900)
    assert store.counters[org_id]["frozen"] == 2, "a team with no allowance hold has nothing to freeze"


@pytest.mark.usefixtures("uncovered")
async def test_a_freeze_the_store_did_not_take_is_sent_until_it_has(org_id, store, monkeypatch):
    """The settlement is committed and cannot be undone for a store that is away. The freeze is
    owed: this process stops taking for the team, and keeps sending."""
    caller = await _caller(org_id)
    epoch = await runtime.take(org_id, 100)
    monkeypatch.setattr(runtime, "_freezes_due", {})
    freeze, away, calls = store.allowance_freeze, [True], []

    async def sometimes_away(org, **kwargs):
        calls.append(org)
        if away[0] and len(calls) % 2:
            return None
        if away[0]:
            raise ConnectionError("store away")
        return await freeze(org, **kwargs)

    monkeypatch.setattr(store, "allowance_freeze", sometimes_away)
    await _instantly(monkeypatch)
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "tagged-over")
    assert await call_settle._platform_settle(mk, 200, observed_override=900) == (900, 900)
    assert runtime._freezes_due == {org_id: 1} and store.counters[org_id].get("frozen", 0) == 0
    assert await runtime.take(org_id, 100) is None, "this process owes the team a freeze"
    while len(calls) < 4:
        await asyncio.sleep(0.001)
    assert runtime._freezes_due == {org_id: 1}, "still sending"
    away[0] = False
    await runtime._freeze_tasks[org_id]
    assert not runtime._freezes_due and store.counters[org_id]["frozen"] == 1
    assert await runtime.take(org_id, 100) == epoch


async def test_a_freeze_is_handed_over_before_the_request_can_be_cancelled(org_id, store):
    """Asking is not a coroutine: nothing the request awaits afterwards has to finish."""
    await runtime.take(org_id, 100)
    assert runtime.freeze(org_id) is not None
    assert await runtime.take(org_id, 100) is None, "owed from the moment it is asked"
    await runtime._freeze_tasks[org_id]
    assert store.counters[org_id]["frozen"] == 1 and not runtime._freezes_due


async def test_a_freeze_asked_while_another_is_on_its_way_is_sent_as_well(org_id, store, monkeypatch):
    """The one on its way may be read, and thawed, by a refill that ran before the second
    settlement committed. Its arrival says nothing about the second."""
    await runtime.take(org_id, 100)
    freeze, on_its_way, arrive = store.allowance_freeze, asyncio.Event(), asyncio.Event()

    async def slow_once(org, **kwargs):
        if not on_its_way.is_set():
            on_its_way.set()
            await arrive.wait()
        return await freeze(org, **kwargs)

    monkeypatch.setattr(store, "allowance_freeze", slow_once)
    first = runtime.freeze(org_id)
    await on_its_way.wait()
    second = runtime.freeze(org_id)
    arrive.set()
    assert await first is True and await second is True
    assert store.counters[org_id]["frozen"] == 2 and not runtime._freezes_due


async def test_a_team_the_store_refuses_does_not_hold_up_anothers_freeze_or_its_own_next(
        org_id, store, monkeypatch):
    """Settlements wait for their freeze to be tried once. That wait must not include the pause
    before another team's next attempt, nor the pause before this team's own."""
    monkeypatch.setattr(runtime, "_FREEZE_RETRY_S", 30.0)
    other, freeze, refused = org_id + 1, store.allowance_freeze, [True]

    async def refuses_one_team(org, **kwargs):
        return None if org == org_id and refused[0] else await freeze(org, **kwargs)

    monkeypatch.setattr(store, "allowance_freeze", refuses_one_team)
    assert await asyncio.wait_for(runtime.freeze(org_id), 1) is False
    assert await asyncio.wait_for(runtime.freeze(other), 1) is True
    assert await asyncio.wait_for(runtime.freeze(org_id), 1) is False, "tried at once, not after the pause"
    refused[0] = False
    assert await asyncio.wait_for(runtime.freeze(org_id), 1) is True
    await asyncio.sleep(0)
    assert not runtime._freezes_due and store.counters[org_id]["frozen"] == 1
    assert not runtime._freeze_tasks and not runtime._freeze_wake


async def test_a_process_about_to_exit_waits_for_the_freezes_it_owes(org_id, store, monkeypatch):
    """A worker tick ends its process. A freeze still being retried would go with it."""
    freeze, away = store.allowance_freeze, [True]

    async def sometimes_away(org, **kwargs):
        return None if away[0] else await freeze(org, **kwargs)

    monkeypatch.setattr(store, "allowance_freeze", sometimes_away)
    assert await runtime.freeze(org_id) is False
    assert await runtime.deliver_owed_freezes(timeout_s=0.02) == 1, "still owed: reported, not hidden"
    away[0] = False
    assert await runtime.deliver_owed_freezes(timeout_s=5) == 0
    assert store.counters[org_id]["frozen"] == 1


@pytest.mark.usefixtures("uncovered")
async def test_an_overrun_outside_the_allowance_before_the_first_publish_holds_the_new_counter(
        org_id, store, monkeypatch):
    """The first refill has committed its hold and not published. A tagged call overruns now:
    there is no counter to freeze, and the one the refill builds read the balance before it."""
    caller = await _caller(org_id)
    add = store.allowance_add
    mk = _call(org_id)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={"user": "u"}), "tagged-over")

    async def overrun_lands_first(*args, **kwargs):
        monkeypatch.setattr(store, "allowance_add", add)
        await call_settle._platform_settle(mk, 200, observed_override=900)
        return await add(*args, **kwargs)

    monkeypatch.setattr(store, "allowance_add", overrun_lands_first)
    assert await runtime.take(org_id, 100) is None, "built frozen"
    counter = store.counters[org_id]
    assert (counter["avail"] > 0, counter["frozen"], counter["thawed"]) == (True, 1, 0)
    assert await runtime.take(org_id, 100), "the next refill read the balance after the overrun"


async def test_a_settle_entry_that_cannot_be_read_back_is_not_answered_as_free(
        org_id, store, monkeypatch):
    async def broken(db, org, call_id):
        raise ConnectionError("database down")

    epoch = await runtime.take(org_id, 600)
    monkeypatch.setattr(allowance, "settled_micro", broken)
    assert await _finish(org_id, "over", epoch, 600, billable=True, actual_micro=900) == 900


async def test_a_counter_lost_during_a_refill_is_not_left_frozen_for_good(org_id, store):
    """The refill read three freezes, then the store lost the counter. The rebuilt one has none,
    and thawing it to three would leave the two counts unequal with nothing to raise the other."""
    epoch = await runtime.take(org_id, 600)
    for _ in range(3):
        await store.allowance_freeze(org_id)
    add = store.allowance_add

    async def lost_first(org, *args, **kwargs):
        store.counters.pop(org)
        return await add(org, *args, **kwargs)

    store.allowance_add = lost_first
    try:
        assert await runtime.take(org_id, 100) == epoch
    finally:
        store.allowance_add = add
    assert await runtime.take(org_id, 100) == epoch


# ---- the retry queue's bound -------------------------------------------------------------------
async def test_calls_are_admitted_only_while_there_is_a_place_for_their_charge(
        org_id, store, monkeypatch):
    """Calls arriving together, and charges being written, all count: a place is taken before
    the first await and handed to the writer until its row is known written."""
    monkeypatch.setattr(runtime, "_MAX_OWED", 3)
    monkeypatch.setattr(runtime, "_in_flight", [0])
    await runtime.take(org_id, 100)  # opens the allowance, so the next takes are one step each
    taken = await asyncio.gather(*(runtime.take(org_id, 100) for _ in range(6)))
    assert sum(1 for epoch in taken if epoch) == 2 and runtime._in_flight == [3]
    epoch = next(epoch for epoch in taken if epoch)
    await _finish(org_id, "a", epoch, 100, billable=False)
    assert runtime._in_flight == [2] and await runtime.take(org_id, 100) == epoch

    release = asyncio.Event()
    write = runtime._ChargeWriter._write

    async def slow(rows, **kwargs):
        await release.wait()
        return await write(rows, **kwargs)

    monkeypatch.setattr(runtime._ChargeWriter, "_write", staticmethod(slow))
    charging = asyncio.create_task(_finish(org_id, "b", epoch, 100, billable=True))
    await asyncio.sleep(0.02)  # the batch has left the pending list and is being written
    assert (runtime._in_flight, runtime._charges.owed) == ([2], 1)
    assert await runtime.take(org_id, 100) is None, "the row being written still holds its place"
    release.set()
    assert await charging == 100
    assert runtime._charges.owed == 0 and await runtime.take(org_id, 100) == epoch


async def test_a_take_is_on_the_call_before_the_auto_top_up_read_can_be_cancelled(
        org_id, store, monkeypatch):
    caller, mk = await _caller(org_id), _call(org_id)
    caller.org.autotopup_enabled, caller.org.autotopup_consented_at = True, ledger._now()
    reading = asyncio.Event()

    async def never_returns(org):
        reading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(call_reserve, "_schedule_autotopup_after", never_returns)
    reserve = asyncio.create_task(
        call_reserve._platform_reserve(mk, caller, call_ref="c-1", allow_allowance=True))
    await reading.wait()
    reserve.cancel()
    await asyncio.gather(reserve, return_exceptions=True)
    assert mk.allowance_epoch and mk.call_id == "c-1"
    await call_settle._finish_cancelled_call(None, mk, "c-1")
    assert store.counters[org_id]["avail"] == CHUNK and runtime._in_flight[0] == 0


async def test_a_charge_rewritten_after_it_was_applied_does_not_mark_its_question_again(
        org_id, store, monkeypatch):
    """The first attempt committed, the charge was folded and its queue row deleted. To the
    rewrite the row looks new, but the first attempt already counted the paid question."""
    marked = []

    async def note(db, uses):
        marked.extend(uses)

    monkeypatch.setattr(runtime.archive, "note_org_uses_in_transaction", note)
    rows = [(allowance.Charge("a", org_id, "e", 100), (org_id, "question-a"))]
    await runtime._ChargeWriter._write(rows)
    await _fold(org_id)
    await runtime._ChargeWriter._write(rows, again=True)
    assert marked == [(org_id, "question-a")]
    assert await _queued(org_id) == 0, "and its row is not left queued for a second charge"
    assert await _fold(org_id) == allowance.Folded()


# ---- keeping up with the queue -----------------------------------------------------------------
async def test_request_processes_queue_charges_and_the_background_loop_applies_them(org_id, store):
    """Neither a refill nor the charge writer folds: the connections folding uses must not grow
    with traffic. However long the queue, one pass of the loop brings it down."""
    for round_ in range(3):
        for index in range(20):
            epoch = await runtime.take(org_id, CHUNK // 20)  # twenty calls spend one chunk
            await _finish(org_id, f"r{round_}-{index}", epoch, CHUNK // 20, billable=True)
    assert runtime.refills(org_id) == 3 and await _queued(org_id) == 60
    assert await allowance_sweep.fold_queued_once(session_maker) == 60
    assert await _queued(org_id) == 0 and store.leases == {}
    balance, hold = await _state(org_id)
    assert balance == GRANT - 3 * CHUNK and store.counters[org_id]["avail"] <= hold


async def test_a_pass_that_drains_a_stale_queue_publishes_no_throttle(org_id, store, monkeypatch):
    """The wait a pass reads comes before its fold: a team whose old queue that same pass
    emptied is no backlog, and must not be throttled for it (money.md "Team backpressure")."""
    from treg.application import allowance_backpressure
    from treg.infra import team_backpressure
    settings = get_settings()
    monkeypatch.setattr(settings, "money_backpressure_oldest_s", 60)
    allowance_backpressure.reset()
    for index in range(3):
        epoch = await runtime.take(org_id, 10)
        await _finish(org_id, f"stale-{index}", epoch, 10, billable=True)
    async with session_maker() as db:
        await db.execute(update(CallCharge).where(CallCharge.org_id == org_id).values(
            created_at=utcnow_naive() - timedelta(seconds=600)))
        await db.commit()
    await store.set_text(team_backpressure.share_key((0, 1)), str(org_id), 15)
    assert await allowance_sweep.fold_queued_once(session_maker, shard=(0, 1)) == 3
    assert await _queued(org_id) == 0
    assert team_backpressure.share_key((0, 1)) not in store.texts
    allowance_backpressure.reset()


async def test_a_pass_folds_a_few_batches_of_a_team_and_comes_back_for_the_rest(
        org_id, store, monkeypatch):
    """One long queue must not keep the other teams waiting."""
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCH", 2)
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCHES_PER_PASS", 2)
    for index in range(5):
        epoch = await runtime.take(org_id, 10)
        await _finish(org_id, f"cheap-{index}", epoch, 10, billable=True)
    assert await allowance_sweep.fold_queued_once(session_maker) == 4
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await allowance_sweep.fold_queued_once(session_maker) == 0
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK - 50)


async def _run_workers(count, seconds, *, every_s, stagger_s=0.0):
    tasks = []
    for _ in range(count):
        tasks.append(asyncio.create_task(allowance_sweep.worker(fold_every_s=every_s)))
        await asyncio.sleep(stagger_s)
    await asyncio.sleep(seconds)
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("shards", [1, 4])
async def test_one_process_at_a_time_runs_the_pass_over_a_share(store, monkeypatch, shards):
    """Every process runs the loop, and each pass reads the teams with queued charges: run by
    every process every second, that reading cost the database more than the folding. A process
    whose store says every share is taken pauses; one whose store cannot answer still runs, over
    every team."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: shards)
    passes: list[tuple] = []

    async def counted(session_maker, *, sweep, keep_going=None, shard=None):
        passes.append((sweep, shard))
        return 0

    monkeypatch.setattr(allowance_sweep, "run_once", counted)
    keys = [allowance_sweep.pass_key((index, shards)) for index in range(shards)]
    for key in keys:
        store.leases[key] = "another process"
    await _run_workers(1, 0.05, every_s=0.005)
    assert passes == []
    del store.leases[keys[-1]]
    await _run_workers(1, 0.05, every_s=0.005)
    assert passes and passes[0][0] is True, "the first pass it runs is a sweep too"
    assert {shard for _, shard in passes} == {(shards - 1, shards)}, "only the share left free"
    passes.clear()
    store.lease_answer = "unavailable"
    await _run_workers(1, 0.05, every_s=0.005)
    assert passes and {shard for _, shard in passes} == {None}


def test_one_share_keeps_the_lease_name_of_a_single_pass():
    """Processes of a build before shares run beside the new ones during a deploy: with one
    share they take the same lease."""
    assert allowance_sweep.pass_key((0, 1)) == allowance_sweep._PASS_KEY
    assert allowance_sweep.pass_key((1, 4)) != allowance_sweep.pass_key((1, 8))


async def test_shares_fold_side_by_side_and_never_the_same_share_twice(store, monkeypatch):
    """With more shares, as many processes fold at once, each over teams no other one has."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 2)
    running: dict = {}
    overlap, side_by_side = [], []

    async def slow(session_maker, *, sweep, keep_going=None, shard=None):
        overlap.append(running.get(shard, 0) > 0)
        running[shard] = running.get(shard, 0) + 1
        side_by_side.append(sum(running.values()))
        await asyncio.sleep(0.05)
        running[shard] -= 1
        return 1

    monkeypatch.setattr(allowance_sweep, "run_once", slow)
    await _run_workers(4, 0.3, every_s=0.01, stagger_s=0.005)
    assert overlap and not any(overlap)
    assert max(side_by_side) == 2


async def test_a_share_folds_only_its_teams_and_the_longest_wait_first(
        org_id, store, monkeypatch):
    """A pass over a share reads and folds only the teams in it, and the team whose oldest
    charge has waited longest comes first."""
    epoch = await runtime.take(org_id, 10)
    await _finish(org_id, "share-only", epoch, 10, billable=True)
    mine, other = (org_id % 2, 2), ((org_id + 1) % 2, 2)
    assert await allowance_sweep.fold_queued_once(session_maker, shard=other) == 0
    assert await _queued(org_id) == 1
    assert await allowance_sweep.fold_queued_once(session_maker, shard=mine) == 1
    assert await _queued(org_id) == 0


async def test_the_team_waiting_longest_is_folded_first(org_id, store, monkeypatch):
    """A pass that stops early (its lease lost) has still brought down the longest wait."""
    later = org_id + 1
    async with session_maker() as db:
        db.add(Org(id=later, name="later", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, later, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(call, team, "e.metered", 400, reserved_micro=400)
            for team, call in ((org_id, "newer"), (later, "older"))])
        await db.commit()
    async with session_maker() as db:  # the higher team number has waited longer, not starved
        await db.execute(update(CallCharge).where(CallCharge.call_id == "older").values(
            created_at=ledger._now() - timedelta(seconds=allowance_sweep._STARVED_AFTER_S // 2)))
        await db.commit()
        assert await allowance.orgs_with_queued_charges(db, ledger._now()) == [later, org_id]
    folded: list[int] = []
    real = allowance_sweep._fold_team

    async def first_only(session_maker, team, oldest=None, *args, **kwargs):
        folded.append(team)
        return await real(session_maker, team)

    monkeypatch.setattr(allowance_sweep, "_fold_team", first_only)
    assert await allowance_sweep.fold_queued_once(
        session_maker, keep_going=lambda: not folded) == 1
    assert folded == [later] and await _queued(org_id) == 1


async def test_the_pause_after_an_idle_pass_is_shared_by_every_process(store, monkeypatch):
    """Released at once after an idle pass, the lease would go to whichever process woke next,
    and processes waking at different moments would each scan once per pause anyway."""
    passes: dict = {}

    async def idle(session_maker, *, sweep, keep_going=None, shard=None):
        passes[shard] = passes.get(shard, 0) + 1
        return 0

    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 2)
    monkeypatch.setattr(allowance_sweep, "run_once", idle)
    await _run_workers(6, 0.3, every_s=0.05, stagger_s=0.008)
    assert passes and max(passes.values()) <= 9, (
        f"{passes} passes in 0.3 s; one per share per pause is about 7")


async def test_a_long_pass_keeps_the_lease(store, monkeypatch):
    """A pass that outlives the lease's time would let a second process start one beside it."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 1)
    monkeypatch.setattr(allowance_sweep, "_PASS_LEASE_MS", 60)
    running, overlapped = [0], []

    async def slow(session_maker, *, sweep, keep_going=None, shard=None):
        running[0] += 1
        overlapped.append(running[0] > 1)
        await asyncio.sleep(0.2)
        running[0] -= 1
        return 1

    monkeypatch.setattr(allowance_sweep, "run_once", slow)
    await _run_workers(2, 0.5, every_s=0.01, stagger_s=0.02)
    assert overlapped and not any(overlapped)


async def test_a_cancelled_worker_stops_while_its_renewal_winds_down(store, monkeypatch):
    """Shutdown cancels each background task once and waits for it. The cancellation may land
    while the pass lease waits for its renewal task to finish; it must still end the worker."""
    monkeypatch.setattr(allowance_sweep, "_PASS_LEASE_MS", 30)
    renewing, finish = asyncio.Event(), asyncio.Event()

    renewed_keys: list[str] = []

    async def stubborn_renew(key, token, ttl_ms, *, deadline=None):
        renewed_keys.append(key)
        renewing.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            await finish.wait()
            raise
        return "renewed"

    stop = [False]

    async def until_renewing(session_maker, *, sweep, keep_going=None, shard=None):
        if stop[0]:
            raise asyncio.CancelledError
        await renewing.wait()
        return 1

    monkeypatch.setattr(store, "renew_lease", stubborn_renew)
    monkeypatch.setattr(allowance_sweep, "run_once", until_renewing)
    task = asyncio.create_task(allowance_sweep.worker(fold_every_s=0.005))
    await renewing.wait()
    await asyncio.sleep(0.01)
    task.cancel()
    finish.set()
    await asyncio.wait({task}, timeout=0.5)
    stopped_on_its_own = task.done()
    stop[0] = True  # ends a worker that swallowed its cancellation, so a failure cannot hang
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert stopped_on_its_own and task.cancelled()
    taken = renewed_keys[0]
    assert taken.startswith(allowance_sweep._PASS_KEY) and not taken.endswith(":sweep")
    held = [key for key in store.leases
            if key.startswith(allowance_sweep._PASS_KEY) and not key.endswith(":sweep")]
    assert taken not in store.leases and held == [], "the share's lease is given back on the way out"


async def test_a_renewal_the_store_could_not_answer_is_asked_again(store, monkeypatch):
    """A store that fails once and comes back while the lease is still valid must not leave a
    long pass without its lease."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 1)
    monkeypatch.setattr(allowance_sweep, "_PASS_LEASE_MS", 60)
    answers = ["unavailable"]
    renew = store.renew_lease

    async def flaky_renew(key, token, ttl_ms, *, deadline=None):
        if answers:
            return answers.pop()
        return await renew(key, token, ttl_ms, deadline=deadline)

    running, overlapped = [0], []

    async def slow(session_maker, *, sweep, keep_going=None, shard=None):
        running[0] += 1
        overlapped.append(running[0] > 1)
        await asyncio.sleep(0.2)
        running[0] -= 1
        return 1

    monkeypatch.setattr(store, "renew_lease", flaky_renew)
    monkeypatch.setattr(allowance_sweep, "run_once", slow)
    await _run_workers(2, 0.4, every_s=0.01, stagger_s=0.03)
    assert overlapped and not any(overlapped)


async def test_a_team_whose_rows_stay_locked_does_not_hold_up_the_others(
        org_id, store, monkeypatch, caplog):
    """One process folds for every team, so a fold gives up a team whose rows another session
    keeps locked past the lock wait, and goes on to the next."""
    async with session_maker() as db:
        db.add(Org(id=org_id + 1, name="later", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, org_id + 1, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in (org_id, org_id + 1)])
        await db.commit()
    fold = allowance.fold_charges_in_transaction

    async def locked_first(db, team, **kwargs):
        if team == org_id:
            raise DBAPIError("SELECT", None, Exception("canceling statement due to lock timeout"))
        return await fold(db, team, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", locked_first)
    with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
        assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await _queued(org_id) == 1 and await _queued(org_id + 1) == 0
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.fixture
def fold_skip_lines(monkeypatch, caplog):
    """`fold_skip_lines()` is every `allowance_fold_skips` line the default sink wrote, each
    one physical line of JSON."""
    monkeypatch.setattr(allowance_sweep, "_skips", {})
    caplog.set_level(logging.INFO, logger=allowance_sweep._skip_log.name)
    out = io.StringIO()
    sinks = [h for h in allowance_sweep._skip_log.handlers if type(h) is logging.StreamHandler]
    assert sinks and not allowance_sweep._skip_log.propagate
    for handler in sinks:
        monkeypatch.setattr(handler, "stream", out)

    def lines():
        raw = [line for line in out.getvalue().splitlines() if line]
        assert all(line.startswith("allowance_fold_skips {") for line in raw), raw
        return [json.loads(line.split(" ", 1)[1]) for line in raw]
    return lines


@pytest.mark.parametrize("reason", [
    "lease_held", "busy_lock", "admission_timeout", "lock_timeout", "failed"])
async def test_every_team_a_fold_gives_up_is_logged_with_how_long_its_queue_waited(
        org_id, store, monkeypatch, fold_skip_lines, reason):
    """A busy team skipped on every pass grows its queue silently otherwise: each skip is
    counted by reason and the minute's line names the teams whose charges waited longest."""
    monkeypatch.setattr(allowance_sweep, "_SKIP_LOG_EVERY_S", 0.0)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id, "e.metered", 400, reserved_micro=400)])
        await db.execute(update(CallCharge).where(CallCharge.call_id == "queued").values(
            created_at=utcnow_naive() - timedelta(seconds=90)))
        await db.commit()
    lock = runtime.money_lock(org_id)
    if reason == "lease_held":
        store.leases[runtime.money_key(org_id)] = "another process"
    elif reason == "busy_lock":
        await lock.acquire()
    elif reason == "admission_timeout":
        async def waited_out():
            raise runtime.money_admission.AdmissionTimeout("wait_timeout")
        monkeypatch.setattr(allowance_sweep.money_admission, "admit", _admission(waited_out))
    else:
        message = "canceling statement due to lock timeout" if reason == "lock_timeout" else "boom"

        async def stuck(db, team, **kwargs):
            raise DBAPIError("SELECT", None, Exception(message))
        monkeypatch.setattr(allowance, "fold_charges_in_transaction", stuck)
    try:
        assert await allowance_sweep.fold_queued_once(session_maker) == 0
    finally:
        if lock.locked():
            lock.release()
    assert await _queued(org_id) == 1
    [line] = fold_skip_lines()
    assert line["kind"] == "fold" and line["reason"] == reason
    assert line["skips"] == 1 and line["orgs"] == 1 and line["oldest_s"] >= 89
    assert line["top"][0][:2] == [org_id, 1] and line["top"][0][2] >= 89


async def test_a_team_this_process_is_working_on_is_logged_as_its_own_lock_not_another_process(
        org_id, store, fold_skip_lines):
    """A request of this process holds the team's lease and its money lock together; calling
    that `lease_held` would send whoever reads the line looking for another process."""
    store.leases[runtime.money_key(org_id)] = "a request of this process"
    lock = runtime.money_lock(org_id)
    await lock.acquire()
    try:
        assert await allowance_sweep._fold_team(session_maker, org_id) is None
        assert not await allowance_sweep._close_idle(session_maker, org_id, utcnow_naive())
    finally:
        lock.release()
    allowance_sweep._log_due_skips(time.monotonic() + allowance_sweep._SKIP_LOG_EVERY_S)
    assert sorted((line["kind"], line["reason"]) for line in fold_skip_lines()) == [
        ("close", "busy_lock"), ("fold", "busy_lock")]


async def test_a_minute_of_skips_is_one_line_per_reason_with_the_stalest_teams_first(
        fold_skip_lines):
    now = utcnow_naive()
    for team in range(1, 8):
        for _ in range(team):
            allowance_sweep._note_skip("fold", team, "lease_held",
                                       now - timedelta(seconds=10 * team))
    allowance_sweep._note_skip("close", 3, "admission_timeout")
    assert fold_skip_lines() == [], "nothing before the minute is up"
    allowance_sweep._log_due_skips(time.monotonic() + allowance_sweep._SKIP_LOG_EVERY_S)
    lines = {(line["kind"], line["reason"]): line for line in fold_skip_lines()}
    folds = lines[("fold", "lease_held")]
    assert folds["skips"] == 28 and folds["orgs"] == 7 and folds["oldest_s"] >= 70
    assert [team for team, _, _ in folds["top"]] == [7, 6, 5, 4, 3]
    assert lines[("close", "admission_timeout")]["top"] == [[3, 1, None]]
    assert allowance_sweep._skips == {}


async def test_a_process_that_no_longer_gets_a_share_still_logs_the_skips_it_counted(
        store, monkeypatch, fold_skip_lines):
    """Skips are otherwise logged at the end of a pass: a process whose share went to another
    process would keep them unwritten for as long as every share stays taken."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 1)
    monkeypatch.setattr(allowance_sweep, "_SKIP_LOG_EVERY_S", 0.05)
    store.leases[allowance_sweep.pass_key((0, 1))] = "another process"

    async def no_pass(*args, **kwargs):
        raise AssertionError("every share is taken, so this process runs no pass")
    monkeypatch.setattr(allowance_sweep, "run_once", no_pass)
    allowance_sweep._note_skip("fold", 7, "lease_held", utcnow_naive() - timedelta(seconds=40))
    task = asyncio.create_task(allowance_sweep.worker(fold_every_s=0.01))
    try:
        for _ in range(100):
            if fold_skip_lines():
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    [line] = fold_skip_lines()
    assert line["top"][0][:2] == [7, 1] and line["top"][0][2] >= 40


async def _busy_team(store, org_id: int, stop: asyncio.Event, turns: list) -> None:
    """The team's own refills in other processes: whenever the team's lease is free one of them
    takes it at once, as the refill path asks for it (`acquire_money_lease`), with no moment in
    between for anyone else."""
    key = runtime.money_key(org_id)
    while not stop.is_set():
        token = uuid4().hex
        if await runtime.acquire_money_lease(store, org_id, token, 1000) == "acquired":
            turns.append(time.monotonic())
            await asyncio.sleep(0.02)
            await store.release_lease(key, token)
        else:
            await asyncio.sleep(0.001)


async def _queue_charge(org_id: int, call_id: str, waited_s: int) -> None:
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge(call_id, org_id, "e.metered", 400, reserved_micro=400)])
        await db.execute(update(CallCharge).where(CallCharge.call_id == call_id).values(
            created_at=utcnow_naive() - timedelta(seconds=waited_s)))
        await db.commit()


@pytest.mark.parametrize("waited_s, starved", [(5, False), (60, True)])
async def test_a_team_kept_busy_by_its_own_requests_is_still_folded_once_its_queue_is_stale(
        org_id, store, monkeypatch, caplog, fold_skip_lines, waited_s, starved):
    """A team whose own refills take its lease the moment it is free was skipped on every pass,
    and its queue grew for as long as its traffic lasted. A queue younger than
    `_STARVED_AFTER_S` is still skipped at once, so busy teams do not slow the pass; a staler
    one gets a turn: the fold claims the team's lease, gets it after the current holder, folds,
    and gives the team its lease back."""
    monkeypatch.setattr(allowance_sweep, "_SKIP_LOG_EVERY_S", 0.0)
    await _queue_charge(org_id, "queued", waited_s)
    stop, turns = asyncio.Event(), []
    busy = asyncio.create_task(_busy_team(store, org_id, stop, turns))
    try:
        while not turns:
            await asyncio.sleep(0.001)
        began = time.monotonic()
        with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
            folded = await allowance_sweep.fold_queued_once(session_maker)
        took_s = time.monotonic() - began
        before = len(turns)
        await asyncio.sleep(0.1)
        assert len(turns) > before, "the team's requests have the lease again"
    finally:
        stop.set()
        await busy
    if not starved:
        assert folded == 0 and await _queued(org_id) == 1 and took_s < 0.1
        [line] = fold_skip_lines()
        assert line["reason"] == "lease_held"
    else:
        assert folded == 1 and await _queued(org_id) == 0
        assert took_s < 1.0, "within one holder's turn, far inside the fold's own turn"
        assert fold_skip_lines() == []
        assert any(r.getMessage().startswith(f"allowance_fold_starved org_id={org_id} ")
                   for r in caplog.records)
    assert runtime.fold_claim_key(org_id) not in store.leases


async def test_a_starved_team_whose_lease_never_frees_is_given_up_when_its_turn_ends(
        org_id, store, monkeypatch, fold_skip_lines):
    monkeypatch.setattr(allowance_sweep, "_SKIP_LOG_EVERY_S", 0.0)
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.1)
    await _queue_charge(org_id, "queued", 600)
    store.leases[runtime.money_key(org_id)] = "a session that never ends"
    began = time.monotonic()
    assert await allowance_sweep.fold_queued_once(session_maker) == 0
    assert 0.1 <= time.monotonic() - began < 0.5
    [line] = fold_skip_lines()
    assert line["reason"] == "lease_held" and line["oldest_s"] >= 599
    assert runtime.fold_claim_key(org_id) not in store.leases, "the claim is given back"


async def test_a_starved_turn_that_is_over_starts_no_batch_and_no_wait_outlasts_it(
        org_id, store, monkeypatch):
    """Once a starved team's turn is over its fold goes back to the other teams: a batch that
    ends past the turn is the last, and no admission wait runs past the turn's end."""
    from types import SimpleNamespace

    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.2)
    await _queue_charge(org_id, "queued", 600)
    waits, batches = [], []

    @contextlib.asynccontextmanager
    async def admit(org_ids, *, max_wait_s, priority=False, **named):
        if not priority:  # the team's own sessions keep its admission from a plain try
            raise runtime.money_admission.AdmissionTimeout("wait_timeout")
        waits.append((asyncio.get_running_loop().time(), max_wait_s))
        yield

    async def a_full_batch_each_time(db, team, **kwargs):
        batches.append(time.monotonic())
        await asyncio.sleep(0.15)
        return SimpleNamespace(calls=0, overran=False, claimed=allowance_sweep._FOLD_BATCH)

    monkeypatch.setattr(allowance_sweep.money_admission, "admit", admit)
    monkeypatch.setattr(allowance, "fold_charges_in_transaction", a_full_batch_each_time)
    await allowance_sweep.fold_queued_once(session_maker)
    assert len(batches) == 2, "the batch begun inside the turn is the last"
    (first_at, first_s), (second_at, second_s) = waits
    turn_ends = first_at + first_s
    assert first_s <= 0.2 and second_at + second_s <= turn_ends + 0.01


async def test_a_starved_turn_waiting_for_a_connection_begins_no_transaction_past_its_end(
        org_id, store, monkeypatch, fold_skip_lines):
    """Admission is bounded by the turn, but the connection was then taken with the pool's own
    timeout: a pool kept busy by other work could begin the fold's first transaction long after
    the turn was over."""
    monkeypatch.setattr(allowance_sweep, "_SKIP_LOG_EVERY_S", 0.0)
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.1)
    await _queue_charge(org_id, "queued", 600)
    real_admit, began_at = allowance_sweep.money_admission.admit, []

    def admit(org_ids, *, priority=False, **named):
        if not priority:  # the team's own sessions keep its admission from a plain try
            raise runtime.money_admission.AdmissionTimeout("wait_timeout")
        return real_admit(org_ids, priority=priority, **named)

    sessions = []

    def busy_pool():
        """After the pass's listing, a session whose first use, however it comes, waits for
        the pool."""
        db, waited = session_maker(), []
        sessions.append(db)
        if len(sessions) == 1:
            return db

        def after_the_pool(method):
            async def slow(*args, **kwargs):
                if not waited:
                    await asyncio.sleep(0.5)
                    waited.append(True)
                    began_at.append(time.monotonic())
                return await method(*args, **kwargs)
            return slow

        db.connection, db.execute = after_the_pool(db.connection), after_the_pool(db.execute)
        return db

    monkeypatch.setattr(allowance_sweep.money_admission, "admit", admit)
    began = time.monotonic()
    assert await allowance_sweep.fold_queued_once(busy_pool) == 0
    assert time.monotonic() - began < 0.3 and began_at == []
    assert await _queued(org_id) == 1
    assert [line["reason"] for line in fold_skip_lines()] == ["admission_timeout"]


async def test_a_starved_turns_row_lock_wait_is_capped_at_what_is_left_of_its_share(
        org_id, store, monkeypatch):
    """Every other wait of a starved turn ends with its share, but a statement waiting for the
    team's row locks waited the full `LOCK_WAIT_MS`: rows held by another session could spend
    the shares of the starved teams after it."""
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.2)
    await _queue_charge(org_id, "queued", 600)
    real_admit, caps = allowance_sweep.money_admission.admit, []

    def admit(org_ids, *, priority=False, **named):
        if not priority:  # the team's own sessions keep its admission from a plain try
            raise runtime.money_admission.AdmissionTimeout("wait_timeout")
        return real_admit(org_ids, priority=priority, **named)

    async def record(db, wait_ms=1000):
        caps.append(wait_ms)

    monkeypatch.setattr(allowance_sweep.money_admission, "admit", admit)
    monkeypatch.setattr(allowance_sweep, "bound_lock_wait", record)
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    [cap] = caps
    assert 0 < cap <= 200


async def test_a_late_release_of_one_starved_batchs_lease_cannot_free_the_next(
        org_id, store, monkeypatch):
    """Every batch of a starved turn takes the team's lease as the claim's owner, but each under
    a token of its own: a release of the first batch's lease that arrives late (a retried
    release, a cancelled acquire's cleanup) leaves the second batch's lease in place."""
    from types import SimpleNamespace

    await _queue_charge(org_id, "queued", 600)
    key, tokens, kept = runtime.money_key(org_id), [], []

    async def two_batches(db, team, **kwargs):
        tokens.append(store.leases[key])
        if len(tokens) == 2:
            await store.release_lease(key, tokens[0])
            kept.append(store.leases.get(key))
            return SimpleNamespace(calls=0, overran=False, claimed=0)
        return SimpleNamespace(calls=0, overran=False, claimed=allowance_sweep._FOLD_BATCH)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", two_batches)
    await allowance_sweep.fold_queued_once(session_maker)
    assert len(tokens) == 2 and tokens[0] != tokens[1]
    assert kept == [tokens[1]], "the late release deleted nothing"


async def test_starved_turns_come_after_the_rest_of_the_shard_from_one_budget_a_pass(
        org_id, store, monkeypatch, fold_skip_lines):
    """The pass is one loop, so a starved team's turn would hold up every team listed after it,
    and each starved team would add a turn of its own. Two starved teams whose leases never free
    and one fresh team: the fresh one is folded at once, and the two share one turn."""
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.2)
    fresh = org_id + 2
    async with session_maker() as db:
        for team in (org_id + 1, fresh):
            db.add(Org(id=team, name=f"team {team}", slug=uuid4().hex))
        await db.flush()
        for team in (org_id + 1, fresh):
            await ledger.grant(db, team, amount_micro=GRANT)
        await db.commit()
    for team, waited_s in ((org_id, 900), (org_id + 1, 600), (fresh, 5)):
        await _queue_charge(team, f"queued-{team}", waited_s)
    for team in (org_id, org_id + 1):
        store.leases[runtime.money_key(team)] = "a session that never ends"
    fold, folded_at = allowance.fold_charges_in_transaction, {}

    async def timed(db, team, **kwargs):
        folded_at[team] = time.monotonic()
        return await fold(db, team, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", timed)
    began = time.monotonic()
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    took_s = time.monotonic() - began
    assert folded_at[fresh] - began < 0.1, "not behind the starved teams' turn"
    assert 0.2 <= took_s < 0.35, "one turn for both starved teams, not one each"
    allowance_sweep._log_due_skips(time.monotonic() + allowance_sweep._SKIP_LOG_EVERY_S)
    [line] = fold_skip_lines()
    assert line["reason"] == "lease_held" and line["orgs"] == 2


async def test_the_stalest_starved_team_cannot_use_up_every_pass_turn(
        org_id, store, monkeypatch):
    """The stalest busy team stays stalest pass after pass; given the whole shared turn, it
    would use it up every pass and the busy teams behind it would never get theirs. Each takes
    at most an equal share of what is left, and the team behind is folded in its own share."""
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.2)
    behind = org_id + 1
    async with session_maker() as db:
        db.add(Org(id=behind, name=f"team {behind}", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, behind, amount_micro=GRANT)
        await db.commit()
    await _queue_charge(org_id, "stalest", 900)
    await _queue_charge(behind, "behind", 600)
    store.leases[runtime.money_key(org_id)] = "a session that never ends"
    real_admit = allowance_sweep.money_admission.admit

    def admit(org_ids, *, priority=False, **named):
        if not priority:  # the team's own sessions keep its admission from a plain try
            raise runtime.money_admission.AdmissionTimeout("wait_timeout")
        return real_admit(org_ids, priority=priority, **named)

    monkeypatch.setattr(allowance_sweep.money_admission, "admit", admit)
    began = time.monotonic()
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await _queued(behind) == 0 and await _queued(org_id) == 1
    assert time.monotonic() - began < 0.3


async def test_a_starved_team_whose_first_try_folded_a_batch_still_logs_the_skip_after_it(
        org_id, store, monkeypatch, fold_skip_lines):
    """A starved team's first try does not log its skip, since its turn follows; but a try
    that committed a batch gets no turn, so a skip after that batch is still logged."""
    from types import SimpleNamespace

    monkeypatch.setattr(allowance_sweep, "_SKIP_LOG_EVERY_S", 0.0)
    await _queue_charge(org_id, "queued", 600)
    key = runtime.money_key(org_id)

    async def a_full_batch_then_another_process(db, team, **kwargs):
        store.leases[key] = "another process"
        return SimpleNamespace(calls=0, overran=False, claimed=allowance_sweep._FOLD_BATCH)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction",
                        a_full_batch_then_another_process)
    await allowance_sweep.fold_queued_once(session_maker)
    [line] = fold_skip_lines()
    assert line["reason"] == "lease_held" and line["oldest_s"] >= 599


async def test_a_starved_team_another_fold_has_claimed_is_tried_once_not_waited_for(
        org_id, store, monkeypatch):
    """Two folds of one team (a deploy that changes the number of shares): the one without the
    claim could never get the lease, so it does not spend a turn waiting for it."""
    await _queue_charge(org_id, "queued", 600)
    store.leases[runtime.fold_claim_key(org_id)] = "another fold"
    store.leases[runtime.money_key(org_id)] = "another fold"
    began = time.monotonic()
    assert await allowance_sweep.fold_queued_once(session_maker) == 0
    assert time.monotonic() - began < 0.1
    assert store.leases[runtime.fold_claim_key(org_id)] == "another fold"


# The share a pass holds the lease of: a lane starts only in such a pass.
_ONE_SHARE = (0, 1)


async def _team_beside(org_id: int) -> int:
    other = org_id + 1
    async with session_maker() as db:
        db.add(Org(id=other, name=f"team {other}", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, other, amount_micro=GRANT)
        await db.commit()
    return other


def _slow_for(monkeypatch, slow_team: int, seconds: float) -> None:
    """The pass spends `seconds` on `slow_team`, as on a share of many teams on a busy
    database."""
    real = allowance_sweep._fold_team

    async def slow(session_maker, team, *args, **kwargs):
        if team == slow_team:
            await asyncio.sleep(seconds)
        return await real(session_maker, team, *args, **kwargs)

    monkeypatch.setattr(allowance_sweep, "_fold_team", slow)


async def test_the_stalest_starved_team_is_folded_beside_the_pass_until_its_queue_is_empty(
        org_id, store, monkeypatch, caplog):
    """One visit a pass, a few batches, then the rest of the pass on the share's other teams:
    a team that queues faster than that falls further behind every pass. Folded beside the
    pass, it is folded for as long as the pass runs."""
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCH", 2)
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCHES_PER_PASS", 2)
    other = await _team_beside(org_id)
    for index in range(20):
        await _queue_charge(org_id, f"behind-{index}", 900)
    await _queue_charge(other, "fresh", 5)
    lane_over = asyncio.Event()
    fold_behind, fold_team = allowance_sweep._fold_behind, allowance_sweep._fold_team

    async def lane(*args, **kwargs):
        try:
            return await fold_behind(*args, **kwargs)
        finally:
            lane_over.set()

    async def busy_with_the_other_team_while_the_lane_runs(session_maker, team, *args, **kwargs):
        if team == other:
            await lane_over.wait()
        return await fold_team(session_maker, team, *args, **kwargs)

    monkeypatch.setattr(allowance_sweep, "_fold_behind", lane)
    monkeypatch.setattr(allowance_sweep, "_fold_team", busy_with_the_other_team_while_the_lane_runs)
    with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
        assert await allowance_sweep.fold_queued_once(session_maker, shard=_ONE_SHARE) == 21
    assert await _queued(org_id) == 0 and await _queued(other) == 0
    assert store.leases == {}
    [line] = [r.getMessage() for r in caplog.records
              if r.getMessage().startswith("allowance_fold_behind")]
    assert line.startswith(f"allowance_fold_behind org_id={org_id} ")
    assert "folded=20 " in line and line.endswith("drained=True")
    assert not any(r.getMessage().startswith("allowance_fold_starved") for r in caplog.records)
    balance, _hold = await _state(org_id)
    assert balance == GRANT - 20 * 400, "each charge settled once"


async def test_a_team_the_lane_cannot_have_gets_its_starved_turn_and_the_lane_ends_first(
        org_id, store, monkeypatch, caplog):
    """The team's own sessions hold its lease all pass: the lane commits nothing, counts no
    skip, and is over before the starved turns, where the team gets its turn as before."""
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.1)
    other = await _team_beside(org_id)
    await _queue_charge(org_id, "held", 900)
    await _queue_charge(other, "fresh", 5)
    store.leases[runtime.money_key(org_id)] = "a session that never ends"
    _slow_for(monkeypatch, other, 0.2)
    with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
        assert await allowance_sweep.fold_queued_once(session_maker, shard=_ONE_SHARE) == 1
    assert await _queued(org_id) == 1
    assert not [t for t in asyncio.all_tasks()
                if "_fold_behind" in repr(t.get_coro())], "the lane does not outlive its pass"
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith(f"allowance_fold_behind org_id={org_id} ") and "folded=0 " in m
               for m in messages)
    assert any(m.startswith(f"allowance_fold_starved org_id={org_id} ") for m in messages)
    assert runtime.fold_claim_key(org_id) not in store.leases


async def test_a_pass_cancelled_while_its_lane_folds_leaves_no_lease_and_no_lane(
        org_id, store, monkeypatch):
    """A worker stopped at shutdown cancels the lane with the pass; nothing it held is left
    behind, and what it committed stays committed exactly once."""
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCH", 1)
    monkeypatch.setattr(allowance_sweep, "_BEHIND_RETRY_S", 0.001)
    other = await _team_beside(org_id)
    for index in range(5):
        await _queue_charge(org_id, f"behind-{index}", 900)
    await _queue_charge(other, "fresh", 5)
    _slow_for(monkeypatch, other, 5.0)
    fold = allowance.fold_charges_in_transaction

    async def slow_fold(db, team, **kwargs):
        await asyncio.sleep(0.02)
        return await fold(db, team, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", slow_fold)
    task = asyncio.create_task(allowance_sweep.fold_queued_once(session_maker, shard=_ONE_SHARE))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not [t for t in asyncio.all_tasks() if "_fold_behind" in repr(t.get_coro())]
    assert runtime.money_key(org_id) not in store.leases
    queued = await _queued(org_id)
    balance, _hold = await _state(org_id)
    assert balance == GRANT - (5 - queued) * 400, "every folded charge settled once"


async def test_a_short_pass_still_gives_its_one_hot_team_the_whole_try_it_had_in_place(
        org_id, store, monkeypatch, caplog):
    """The hot team is alone in its share, so the pass is over before its lane begins. The
    lane's first visit is still the whole try the team had in its place, and the starved turn
    after the pass comes on top: never less than before the lane."""
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCH", 2)
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCHES_PER_PASS", 5)
    monkeypatch.setattr(allowance_sweep, "_STARVED_TURN_S", 0.05)
    for index in range(30):
        await _queue_charge(org_id, f"alone-{index}", 900)
    fold = allowance.fold_charges_in_transaction

    async def slow_fold(db, team, **kwargs):  # a busy database: the turn fits a batch or two
        await asyncio.sleep(0.04)
        return await fold(db, team, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", slow_fold)
    with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
        folded = await allowance_sweep.fold_queued_once(session_maker, shard=_ONE_SHARE)
    assert folded >= 10, "at least the five batches of two the try in place folded"
    assert await _queued(org_id) == 30 - folded
    [line] = [r.getMessage() for r in caplog.records
              if r.getMessage().startswith("allowance_fold_behind")]
    assert "folded=10 visits=1 " in line


async def test_a_pass_over_every_team_while_the_store_cannot_answer_starts_no_lane(
        org_id, store, monkeypatch, caplog):
    """The store cannot answer, so every process runs a pass over every team, and each would
    see the same stalest team first: a lane in each would hold a background connection apiece
    on that one team's row locks, the bound of one more fold per share gone at the moment the
    store is failing. Such a pass folds the team in its place, as before the lane."""
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCH", 2)
    monkeypatch.setattr(allowance_sweep, "_FOLD_BATCHES_PER_PASS", 2)
    monkeypatch.setattr(allowance_sweep, "_row_locks", lambda: True)
    other = await _team_beside(org_id)
    for index in range(20):
        await _queue_charge(org_id, f"behind-{index}", 900)
    await _queue_charge(other, "fresh", 5)
    _slow_for(monkeypatch, other, 0.1)
    lanes: list = []

    async def no_lane(*args, **kwargs):
        lanes.append(args)
        raise AssertionError("a lane in a pass over every team")

    monkeypatch.setattr(allowance_sweep, "_fold_behind", no_lane)
    store.lease_answer = "unavailable"
    async with allowance_sweep._pass_lease() as turn:
        assert turn.mine and turn.shard is None
        with caplog.at_level(logging.INFO, logger="treg.money_allowance"):
            assert await allowance_sweep.fold_queued_once(
                session_maker, keep_going=turn.holding, shard=turn.shard) == 5
    assert lanes == [] and await _queued(org_id) == 16 and await _queued(other) == 0
    assert not any(r.getMessage().startswith("allowance_fold_behind") for r in caplog.records)


async def test_a_reading_cancelled_while_the_store_grants_its_lease_gives_the_lease_back(
        org_id, store, monkeypatch):
    """The store granted the team's lease, and the reading (an arena quote) was cancelled before
    the answer reached it: the lease is given back at once, so the next short reserve can take
    the counter back instead of waiting for the lease to expire."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    assert await runtime.take(org_id, 1_000)
    acquire, granted = store.acquire_lease, asyncio.Event()

    async def granted_then_slow(key, token, *args, **kwargs):
        answer = await acquire(key, token, *args, **kwargs)
        if key == runtime.money_key(org_id):
            granted.set()
            await asyncio.sleep(10)
        return answer

    monkeypatch.setattr(store, "acquire_lease", granted_then_slow)
    reading = asyncio.create_task(runtime.reach(org_id, 50_000))
    await granted.wait()
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    monkeypatch.setattr(store, "acquire_lease", acquire)
    await asyncio.sleep(0)
    assert runtime.money_key(org_id) not in store.leases
    assert await runtime.onto_balance(org_id, 50_000) is True


async def test_a_lease_the_store_granted_but_timed_out_answering_is_given_back(
        org_id, store, monkeypatch):
    """The store took the lease and its answer timed out, which the adapter reports as
    "unavailable": the reading gives back whatever its token holds, so the next short reserve
    takes the counter back instead of waiting for the lease to expire."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    assert await runtime.take(org_id, 1_000)
    acquire, dropped = store.acquire_lease, []

    async def granted_but_unanswered(key, token, *args, **kwargs):
        answer = await acquire(key, token, *args, **kwargs)
        if key == runtime.money_key(org_id) and not dropped:
            dropped.append(answer)
            return "unavailable"
        return answer

    monkeypatch.setattr(store, "acquire_lease", granted_but_unanswered)
    await runtime.reach(org_id, 50_000)
    await asyncio.sleep(0)
    assert dropped == ["acquired"] and runtime.money_key(org_id) not in store.leases
    assert await runtime.onto_balance(org_id, 50_000) is True


@pytest.mark.parametrize("where", ["granted", "given_back"])
async def test_a_cap_give_back_cancelled_leaves_no_lease(org_id, store, monkeypatch, where):
    """A daily-cap refusal's give-back (`give_back_for_exact_path`) cancelled after the store
    granted its lease, or after the counter went back and before the lease was released: the
    lease is given back either way, and the team's next reading takes it at once."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.01)
    assert await runtime.take(org_id, 1_000)
    acquire, release, reached = store.acquire_lease, store.release_lease, asyncio.Event()

    async def granted_then_slow(key, token, *args, **kwargs):
        answer = await acquire(key, token, *args, **kwargs)
        if where == "granted" and key == runtime.money_key(org_id):
            reached.set()
            await asyncio.sleep(10)
        return answer

    async def slow_release(key, token):
        if where == "given_back" and not reached.is_set():
            reached.set()
            await asyncio.sleep(0.05)
        return await release(key, token)

    monkeypatch.setattr(store, "acquire_lease", granted_then_slow)
    monkeypatch.setattr(store, "release_lease", slow_release)
    giving = asyncio.create_task(runtime.give_back_for_exact_path(org_id, 80_000))
    await reached.wait()
    giving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await giving
    monkeypatch.setattr(store, "acquire_lease", acquire)
    await asyncio.sleep(0.1)
    assert runtime.money_key(org_id) not in store.leases
    assert (await runtime.reach(org_id, 50_000)).sure


async def test_a_reading_or_a_give_back_leaves_a_claimed_fold_its_turn(org_id, store, monkeypatch):
    """The background fold claimed the team's next lease: a wallet's or an arena's reading and
    a give-back for a short reserve do not take it first, so they cannot starve the fold."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.01)
    assert await runtime.take(org_id, 1_000)
    store.leases[runtime.fold_claim_key(org_id)] = "the fold"
    assert await runtime.onto_balance(org_id, 50_000) is False
    assert await runtime.reach(org_id, 50_000) == runtime.Reach(GRANT, False)
    assert await _given_back(org_id) == []


async def test_a_refusal_is_a_confirmed_shortfall_only_when_the_money_is_nowhere(
        org_id, store, monkeypatch):
    """`onto_balance_or_short` says `short` when the database alone shows the team's money,
    wherever it sits, below the amount. Money in the counter behind a busy lease is a refusal
    and no shortfall: the next call may be paid from that counter."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.01)
    assert await runtime.onto_balance_or_short(org_id, GRANT + 1) == runtime.Onto(False, short=True)
    assert await runtime.take(org_id, 1_000)
    assert await runtime.onto_balance_or_short(org_id, GRANT + 1) == runtime.Onto(False, short=True)
    store.leases[runtime.fold_claim_key(org_id)] = "the fold"
    assert await runtime.onto_balance_or_short(org_id, 50_000) == runtime.Onto(False)


@pytest.fixture
def empty_mark(monkeypatch):
    """The balance-empty mark on, with money admission on for every team."""
    settings = get_settings()
    monkeypatch.setattr(settings, "money_empty_mark_ttl_s", 5)
    monkeypatch.setattr(settings, "money_admission_enabled", True)
    monkeypatch.setattr(settings, "money_admission_org_ids", [])
    monkeypatch.setattr(empty_balance, "_suspects", {})


async def test_a_team_on_the_allowance_with_no_money_is_refused_from_the_mark_alone(
        org_id, store, empty_mark, monkeypatch):
    """The first refusal goes the whole road (the take, the refill that finds no room, the
    refused reserve, the question whether the counter holds the difference) and leaves the
    mark. The next one asks the store for the mark and nothing else: no take, no lease, no
    session. A credit then opens the team's calls on the allowance again."""
    caller = await _caller(org_id)
    async with session_maker() as db:
        await ledger.reserve(db, org_id, "test.allowance", GRANT, call_id="all-of-it")
    with pytest.raises(ReservationFailed) as slow:
        await call_reserve._platform_reserve(_call(org_id), caller, call_ref="slow",
                                             allow_allowance=True)
    assert store.texts == {empty_balance._key(org_id): "600:0"}

    noted, checkouts = _Asked(store), []
    monkeypatch.setattr(kv, "store", lambda: noted)
    engine = session_maker.kw["bind"].sync_engine

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "checkout", checkout)
    try:
        with pytest.raises(ReservationFailed) as fast:
            await call_reserve._platform_reserve(_call(org_id), caller, call_ref="fast",
                                                 allow_allowance=True)
    finally:
        event.remove(engine, "checkout", checkout)
    assert noted.names == ["get_text"] and checkouts == []
    assert fast.value.detail == slow.value.detail
    assert fast.value.retry_after_s == slow.value.retry_after_s == 5

    monkeypatch.setattr(kv, "store", lambda: store)
    monkeypatch.setattr(runtime, "_refused_until", {})
    async with session_maker() as db:
        await ledger.release(db, "all-of-it")
    await asyncio.gather(*empty_balance._clears)
    assert store.texts == {}
    paid = _call(org_id)
    await call_reserve._platform_reserve(paid, caller, call_ref="paid", allow_allowance=True)
    assert paid.allowance_epoch


async def test_money_in_the_counter_behind_a_busy_lease_leaves_no_mark(
        org_id, store, empty_mark, monkeypatch):
    """All of the team's money sits in its allowance hold and the lease is busy, so a call the
    allowance cannot take right now is refused. That refusal proves no shortfall: no mark, and
    the next call is paid from the counter."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.01)
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 1_000)
    store.leases[runtime.fold_claim_key(org_id)] = "the fold"
    with pytest.raises(ReservationFailed) as refusal:
        await call_reserve._platform_reserve(_call(org_id), caller, call_ref="exact")
    assert refusal.value.kind == "insufficient_balance"
    assert store.texts == {}
    del store.leases[runtime.fold_claim_key(org_id)]
    paid = _call(org_id)
    await call_reserve._platform_reserve(paid, caller, call_ref="paid", allow_allowance=True)
    assert paid.allowance_epoch


async def test_a_starved_team_waits_for_this_processs_money_session_within_its_turn(
        org_id, store, monkeypatch):
    await _queue_charge(org_id, "queued", 60)
    lock = runtime.money_lock(org_id)
    await lock.acquire()
    asyncio.get_running_loop().call_later(0.05, lock.release)
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert not lock.locked() and await _queued(org_id) == 0


async def test_renewals_the_store_could_not_answer_are_asked_again_within_the_lease(
        store, monkeypatch):
    """Asked again only at the usual interval, two failed renewals in a row could miss the store
    coming back before the lease runs out."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 1)
    monkeypatch.setattr(allowance_sweep, "_PASS_LEASE_MS", 90)
    answers = ["unavailable", "unavailable"]
    renew = store.renew_lease

    async def flaky_renew(key, token, ttl_ms, *, deadline=None):
        if answers:
            return answers.pop()
        return await renew(key, token, ttl_ms, deadline=deadline)

    running, overlapped = [0], []

    async def slow(session_maker, *, sweep, keep_going=None, shard=None):
        running[0] += 1
        overlapped.append(running[0] > 1)
        await asyncio.sleep(0.25)
        running[0] -= 1
        return 1

    monkeypatch.setattr(store, "renew_lease", flaky_renew)
    monkeypatch.setattr(allowance_sweep, "run_once", slow)
    await _run_workers(2, 0.45, every_s=0.01, stagger_s=0.03)
    assert overlapped and not any(overlapped)


async def test_a_pass_that_lost_its_lease_stops_between_teams(org_id, store):
    """Once the lease is known to be gone another process may run a pass, so this one stops at
    the next team instead of scanning beside it."""
    async with session_maker() as db:
        db.add_all([Org(id=org_id + n, name="later", slug=uuid4().hex) for n in (1, 2)])
        await db.flush()
        for n in (1, 2):
            await ledger.grant(db, org_id + n, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in (org_id, org_id + 1, org_id + 2)])
        await db.commit()
    asked = []

    def holding():
        asked.append(True)
        return len(asked) < 2

    assert await allowance_sweep.fold_queued_once(session_maker, keep_going=holding) == 1
    assert [await _queued(org_id + n) for n in (0, 1, 2)] == [0, 1, 1]


async def test_a_team_a_request_here_is_working_on_does_not_hold_up_the_others(
        org_id, store, monkeypatch):
    """A request in this process can hold the team's lock while it waits on the database; the
    one process folding for every team skips that team instead of queueing behind it."""
    async with session_maker() as db:
        db.add(Org(id=org_id + 1, name="later", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, org_id + 1, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in (org_id, org_id + 1)])
        await db.commit()
    async with runtime.money_lock(org_id):
        folded = await asyncio.wait_for(allowance_sweep.fold_queued_once(session_maker), 2)
    assert folded == 1
    assert await _queued(org_id) == 1 and await _queued(org_id + 1) == 0


async def test_a_fold_on_postgresql_caps_its_wait_for_row_locks(monkeypatch):
    """The cap is what lets the one folding process give up a team whose rows stay locked."""
    ran: list[str] = []

    class Recorder:
        async def execute(self, statement):
            ran.append(str(statement))

    monkeypatch.setattr(infra_db, "_is_sqlite", False)
    await money_session.bound_lock_wait(Recorder())
    assert ran == [f"SET LOCAL lock_timeout = '{money_session.LOCK_WAIT_MS}ms'"]
    monkeypatch.setattr(infra_db, "_is_sqlite", True)
    ran.clear()
    await money_session.bound_lock_wait(Recorder())
    assert ran == []


async def test_passes_reach_every_team_however_many_have_charges_queued(
        org_id, store, monkeypatch):
    """A pass folds a bounded number of teams, the longest-waiting first; the passes after it
    reach the rest, so no team is left behind however many have charges queued."""
    monkeypatch.setattr(allowance_sweep, "_TEAMS_PER_PASS", 1)
    async with session_maker() as db:
        others = [Org(id=org_id + offset, name="later", slug=uuid4().hex) for offset in (1, 2)]
        db.add_all(others)
        await db.flush()
        for other in others:
            await ledger.grant(db, other.id, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in (org_id, org_id + 1, org_id + 2)])
        await db.commit()
    assert [await allowance_sweep.fold_queued_once(session_maker) for _ in range(4)] == [1, 1, 1, 0]
    for team in (org_id, org_id + 1, org_id + 2):
        assert await _queued(team) == 0 and (await _state(team))[0] == GRANT - 400


async def test_teams_another_process_holds_do_not_use_up_a_pass(org_id, store, monkeypatch):
    """A pass works on a bounded number of teams. The teams at the front, longest waiting, may
    all be held by other processes; they must not take the places of the team behind them, pass
    after pass."""
    monkeypatch.setattr(allowance_sweep, "_TEAMS_PER_PASS", 2)
    teams = [org_id + offset for offset in range(3)]
    async with session_maker() as db:
        for team in teams[1:]:
            db.add(Org(id=team, name="later", slug=uuid4().hex))
        await db.flush()
        for team in teams[1:]:
            await ledger.grant(db, team, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in teams])
        for age, team in zip((30, 20, 10), teams):
            await db.execute(update(CallCharge).where(CallCharge.org_id == team).values(
                created_at=ledger._now() - timedelta(minutes=age)))
        await db.commit()
    for team in teams[:2]:  # the two longest waits, held elsewhere for the whole test
        store.leases[runtime.money_key(team)] = "another process"
    for _ in range(3):
        await allowance_sweep.fold_queued_once(session_maker)
    assert [await _queued(team) for team in teams] == [1, 1, 0]


async def _three_waiting_teams(org_id: int) -> list[int]:
    """Three teams with one queued charge each, the first the longest waiting."""
    teams = [org_id + offset for offset in range(3)]
    async with session_maker() as db:
        for team in teams[1:]:
            db.add(Org(id=team, name="later", slug=uuid4().hex))
        await db.flush()
        for team in teams[1:]:
            await ledger.grant(db, team, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in teams])
        for age, team in zip((30, 20, 10), teams):
            await db.execute(update(CallCharge).where(CallCharge.org_id == team).values(
                created_at=ledger._now() - timedelta(minutes=age)))
        await db.commit()
    return teams


async def test_teams_whose_rows_stay_locked_do_not_use_up_a_pass(org_id, store, monkeypatch):
    """A team whose fold gave up on its row locks before committing anything was not worked on:
    it must not take the place of the team behind it."""
    monkeypatch.setattr(allowance_sweep, "_TEAMS_PER_PASS", 1)
    teams = await _three_waiting_teams(org_id)
    fold = allowance.fold_charges_in_transaction

    async def front_locked(db, team, **kwargs):
        if team in teams[:2]:
            raise DBAPIError("SELECT", None, Exception("canceling statement due to lock timeout"))
        return await fold(db, team, **kwargs)

    monkeypatch.setattr(allowance, "fold_charges_in_transaction", front_locked)
    for _ in range(2):
        await allowance_sweep.fold_queued_once(session_maker)
    assert [await _queued(team) for team in teams] == [1, 1, 0]


async def test_a_pass_pages_past_a_full_list_of_teams_it_cannot_have(org_id, store, monkeypatch):
    """The list a pass reads is bounded too. When every team on it is held elsewhere, the pass
    reads on past the last one instead of ending with nothing folded."""
    monkeypatch.setattr(allowance_sweep, "_TEAMS_LISTED", 1)
    teams = await _three_waiting_teams(org_id)
    for team in teams[:2]:
        store.leases[runtime.money_key(team)] = "another process"
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert [await _queued(team) for team in teams] == [1, 1, 0]


async def test_a_team_whose_money_sessions_are_busy_does_not_hold_up_the_teams_behind_it(
        org_id, store, monkeypatch):
    """The pass does not wait its turn behind a team's other money sessions: it leaves that
    team's queue for the next pass and goes on to the next team."""
    monkeypatch.setattr(get_settings(), "money_admission_enabled", True)
    monkeypatch.setattr(allowance_sweep, "_ADMISSION_WAIT_S", 0.05)
    async with session_maker() as db:
        db.add(Org(id=org_id + 1, name="later", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, org_id + 1, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge(f"queued-{team}", team, "e.metered", 400, reserved_micro=400)
            for team in (org_id, org_id + 1)])
        await db.commit()
    store.leases[f"money-admission:org:{org_id}"] = "an exact settle"
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert (await _queued(org_id), await _queued(org_id + 1)) == (1, 0)
    del store.leases[f"money-admission:org:{org_id}"]
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await _queued(org_id) == 0


async def test_an_idle_allowance_whose_team_is_busy_does_not_hold_up_another_teams_charges(
        org_id, store, monkeypatch):
    """The sweep runs before the fold in a pass. A team it cannot close yet is left for the next
    sweep, and the charges queued behind it are applied in this pass."""
    monkeypatch.setattr(get_settings(), "money_admission_enabled", True)
    monkeypatch.setattr(allowance_sweep, "_ADMISSION_WAIT_S", 0.05)
    assert await runtime.take(org_id, 100)
    await _age_heartbeat(org_id, allowance_sweep.idle_after_s() + 5)
    async with session_maker() as db:
        db.add(Org(id=org_id + 1, name="later", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, org_id + 1, amount_micro=GRANT)
        await allowance.record_charges(db, [
            allowance.Charge("queued", org_id + 1, "e.metered", 400, reserved_micro=400)])
        await db.commit()
    store.leases[f"money-admission:org:{org_id}"] = "an exact settle"
    started = time.monotonic()
    assert await allowance_sweep.run_once(session_maker, sweep=True) == 1
    assert time.monotonic() - started < 2
    assert await _queued(org_id + 1) == 0 and (await _state(org_id))[1] > 0, "not closed yet"
    del store.leases[f"money-admission:org:{org_id}"]
    assert await allowance_sweep.sweep_once(session_maker) == 1
    assert await _state(org_id) == (GRANT, 0)


async def test_a_sweep_reaches_an_idle_team_behind_one_it_cannot_close_yet(
        org_id, store, monkeypatch):
    """Idle holds are listed a page at a time. A sweep that only ever read the first page would
    never return the money of the teams after it while the first ones stay busy."""
    monkeypatch.setattr(get_settings(), "money_admission_enabled", True)
    monkeypatch.setattr(allowance_sweep, "_ADMISSION_WAIT_S", 0.05)
    monkeypatch.setattr(allowance_sweep, "_TEAMS_PER_PAGE", 1)
    async with session_maker() as db:
        db.add(Org(id=org_id + 1, name="later", slug=uuid4().hex))
        await db.flush()
        await ledger.grant(db, org_id + 1, amount_micro=GRANT)
        await db.commit()
    for team in (org_id, org_id + 1):
        assert await runtime.take(team, 100)
        await _age_heartbeat(team, allowance_sweep.idle_after_s() + 5)
    store.leases[f"money-admission:org:{org_id}"] = "an exact settle"
    assert await allowance_sweep.sweep_once(session_maker) == 1
    assert (await _state(org_id))[1] > 0 and await _state(org_id + 1) == (GRANT, 0)
    del store.leases[f"money-admission:org:{org_id}"]
    assert await allowance_sweep.sweep_once(session_maker) == 1
    assert await _state(org_id) == (GRANT, 0)


async def test_a_refill_refused_across_midnight_leaves_the_new_days_spend_alone(
        org_id, store, monkeypatch):
    """The debit counted on one day and the refusal came on the next. Taking it back by the
    clock would open the new day's counter below zero, and a daily cap would let more through."""
    async with session_maker() as db:
        await allowance.refill_allowance_in_transaction(db, org_id, 1_000)
        await allowance.record_charges(db, [
            allowance.Charge("overrun", org_id, "e", GRANT * 2, reserved_micro=10)])
        await db.commit()
    now, unbacked, tomorrow = ledger._now, allowance._queued_unbacked, []

    def read_after_midnight(team):
        tomorrow.append(True)
        return unbacked(team)

    monkeypatch.setattr(allowance, "_queued_unbacked", read_after_midnight)
    monkeypatch.setattr(ledger, "_now", lambda: now() + timedelta(days=len(tomorrow)))
    async with session_maker() as db:
        before = (await db.execute(select(
            Org.spent_today_micro, Org.spent_today_day).where(Org.id == org_id))).one()
        result = await allowance.refill_allowance_in_transaction(db, org_id, 500, fold_limit=0)
        await db.commit()
        after = (await db.execute(select(
            Org.spent_today_micro, Org.spent_today_day).where(Org.id == org_id))).one()
    assert tomorrow and result.added_micro == 0 and result.overdrawn
    assert tuple(after) == tuple(before) and after[0] >= 0


async def test_a_refill_does_not_hand_out_what_a_queued_overrun_already_owes(
        org_id, store):
    """A call cost more than it set aside. Its charge is committed and the counter's freeze has
    not arrived. The balance still shows the money the overrun will take, and a refill that
    went by the balance alone would let the next call spend it."""
    assert await runtime.take(org_id, 100)
    async with session_maker() as db:
        await allowance.record_charges(db, [
            allowance.Charge("overrun", org_id, "e", GRANT * 2, reserved_micro=100)])
        await db.commit()
    store.expire()
    assert await runtime.take(org_id, 100) is None
    assert store.counters[org_id]["avail"] == 0
    assert await _state(org_id) == (0, 0) and await _queued(org_id) == 0, (
        "nothing was added, and what the counter held went to the overrun")


async def test_the_background_loop_folds_a_queue_whether_or_not_its_team_is_listed(
        org_id, store, monkeypatch):
    epoch = await runtime.take(org_id, 600)
    await _finish(org_id, "old-1", epoch, 600, billable=True, actual_micro=450)
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])  # no longer listed
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await _queued(org_id) == 0
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK - 450)


async def test_the_background_loop_pauses_only_when_it_found_nothing_to_fold(monkeypatch):
    passes, pauses, sweeps = iter([3, 2, 0]), [], []

    async def fold(session_maker, *, keep_going=None, shard=None) -> int:
        try:
            return next(passes)
        except StopIteration:
            raise asyncio.CancelledError from None

    async def sweep(session_maker, *, keep_going=None, shard=None) -> int:
        sweeps.append(len(pauses))
        return 0

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(allowance_sweep, "fold_queued_once", fold)
    monkeypatch.setattr(allowance_sweep, "sweep_once", sweep)
    monkeypatch.setattr(allowance_sweep.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await allowance_sweep.worker(fold_every_s=1.5, sweep_every_s=3_600)
    assert pauses == [1.5] and sweeps == [0], "one pause, after the empty pass; one sweep so far"


async def test_a_share_handed_to_another_process_is_not_swept_again_within_the_period(
        store, monkeypatch):
    """Shares move between processes from pass to pass. The process taking one over sees when
    its sweep is due instead of sweeping it again at once, and folds what is queued right away."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 4)
    passes: list[tuple] = []

    async def counted(session_maker, *, sweep, keep_going=None, shard=None):
        passes.append((shard, sweep))
        await asyncio.sleep(0.002)
        return 1

    monkeypatch.setattr(allowance_sweep, "run_once", counted)
    await _run_workers(4, 0.2, every_s=0.01, stagger_s=0.005)
    sweeps = [shard for shard, sweep in passes if sweep]
    assert sorted(sweeps) == [(index, 4) for index in range(4)], "one sweep per share"
    assert len(passes) > 4 * 4, "and every other pass went straight to folding"

    passes.clear()
    store.lease_answer = "unavailable"
    await _run_workers(1, 0.05, every_s=0.01)
    assert [sweep for _, sweep in passes][:2] == [True, False], "its own clock without a store"


async def test_an_idle_share_does_not_put_the_only_worker_to_sleep(store, monkeypatch):
    """One process, four shares, one of them always busy: a pass that drew an empty share pauses
    that share, not the process, which goes on to the busy one at once."""
    monkeypatch.setattr(allowance_sweep, "fold_shards", lambda: 4)
    monkeypatch.setattr(allowance_sweep.random, "randrange", lambda count: 0)  # empty share first
    busy, passes, pauses = (3, 4), [], []

    async def one_busy_share(session_maker, *, sweep, keep_going=None, shard=None):
        passes.append(shard)
        if len(passes) >= 20:
            raise asyncio.CancelledError
        return 5 if shard == busy else 0

    real_sleep = asyncio.sleep

    async def pause(seconds: float) -> None:
        pauses.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(allowance_sweep, "run_once", one_busy_share)
    monkeypatch.setattr(allowance_sweep.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await allowance_sweep.worker(fold_every_s=60, sweep_every_s=3_600)
    assert pauses == [], "never asleep while a share has work"
    assert passes[:4] == [(0, 4), (1, 4), (2, 4), busy]
    assert passes[4:] == [busy] * 16, "the idle shares pause; the busy one is folded again at once"


# ---- one money session per team, across processes ---------------------------------------------
async def test_no_allowance_money_session_starts_while_another_process_holds_the_teams_lease(
        org_id, store, monkeypatch):
    """Refill, fold, close: each reads the hold and then writes it. Without row locks (SQLite)
    two processes doing that at once lose a write, so they all take one lease."""
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.02)
    epoch = await runtime.take(org_id, 600)
    await _finish(org_id, "call-1", epoch, 600, billable=True, actual_micro=450)
    async with session_maker() as db:
        await db.execute(update(CallCharge).values(created_at=ledger._now() - timedelta(hours=1)))
        await db.execute(update(Hold).where(Hold.allowance.is_(True)).values(
            heartbeat_at=ledger._now() - timedelta(hours=1)))
        await db.commit()
    store.leases[runtime.money_key(org_id)] = "another-process"
    store.expire()
    await runtime._fold_backlog(org_id, [runtime._BACKLOG_BATCHES])
    assert await allowance_sweep.fold_queued_once(session_maker) == 0
    assert await allowance_sweep.sweep_once(session_maker) == 0
    assert await runtime.take(org_id, 600) is None
    assert await _queued(org_id) == 1 and await _state(org_id) == (GRANT - CHUNK, CHUNK)
    del store.leases[runtime.money_key(org_id)]
    assert await allowance_sweep.fold_queued_once(session_maker) == 1
    assert await allowance_sweep.sweep_once(session_maker) == 1
    assert store.leases == {}


# ---- a daily cap across midnight ---------------------------------------------------------------
async def _move_hold_to_yesterday(org_id: int) -> None:
    """The hold's birth names it; its counter and the charges queued against it carry the same
    name, and all move. A take made before this carries the old name: take again after."""
    born = ledger._now() - timedelta(days=1)
    kv.store().counters[org_id]["epoch"] = (born - datetime(1970, 1, 1)) // timedelta(microseconds=1)
    async with session_maker() as db:
        await db.execute(update(Hold).where(Hold.org_id == org_id, Hold.allowance.is_(True)).values(
            created_at=born))
        await db.execute(update(CallCharge).where(CallCharge.org_id == org_id).values(
            hold_created_at=born))
        # A team's ledger begins before its hold does: the grant moves back too.
        await db.execute(update(LedgerEntry).where(
            LedgerEntry.org_id == org_id, LedgerEntry.kind == "grant").values(
            created_at=born - timedelta(days=1)))
        await db.execute(update(Org).where(Org.id == org_id).values(
            spent_today_day=(ledger._now() - timedelta(days=1)).date()))
        await db.commit()


async def test_an_allowance_carried_over_midnight_cannot_take_the_day_past_its_cap(org_id, store):
    """Yesterday's chunk is spent today; the refill that follows must not add another."""
    cap = CHUNK
    epoch = await runtime.take(org_id, 1_000, daily_cap_micro=cap)
    await _finish(org_id, "warm-up", epoch, 1_000, billable=False)
    await _move_hold_to_yesterday(org_id)
    for index in range(4):
        taken = await runtime.take(org_id, CHUNK // 4, daily_cap_micro=cap)
        await _finish(org_id, f"today-{index}", taken, CHUNK // 4, billable=True)
    assert store.counters[org_id]["avail"] == 0
    assert await runtime.take(org_id, 1_000, daily_cap_micro=cap) is None
    assert await allowance_sweep.fold_queued_once(session_maker) == 4
    async with session_maker() as db:
        assert await ledger.spent_today(db, org_id) == cap
    assert await _state(org_id) == (GRANT - CHUNK, 0)


async def test_an_allowance_already_past_a_lowered_cap_is_drained(org_id, store):
    await runtime.take(org_id, 600, daily_cap_micro=CHUNK)
    await _move_hold_to_yesterday(org_id)
    store.expire()  # the next take refills, and the refill sees the lower cap
    assert await runtime.take(org_id, 600, daily_cap_micro=CHUNK // 2) is None
    assert store.counters[org_id]["avail"] == 0
    assert await _state(org_id) == (GRANT - 600, 600)  # the unfinished take stays in the hold


@pytest.mark.parametrize("switched_off", [False, True])
async def test_the_exact_path_leaves_room_for_an_allowance_carried_over_midnight(
        org_id, store, monkeypatch, switched_off):
    """The hold and its money outlive the switch, so the cap check may not depend on it. With
    the allowance on, what the counter still offers goes back to the balance and the call is
    served against what the hold keeps; with it off, nothing goes back."""
    caller = await _caller(org_id)
    caller.org.daily_cap_micro = CHUNK + 500
    await runtime.take(org_id, 600, daily_cap_micro=CHUNK + 500)
    await _move_hold_to_yesterday(org_id)
    if not switched_off:
        await call_reserve._platform_reserve(
            _call(org_id), caller, CallMeta(tags={"user": "u1"}), "tagged-1", allow_allowance=True)
        assert await _per_call_holds(org_id) == ["tagged-1"]
        assert await _given_back(org_id) == [CHUNK - 600]
        return
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    monkeypatch.setattr(kv, "configured", lambda: False)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(
            _call(org_id), caller, CallMeta(tags={"user": "u1"}), "tagged-1", allow_allowance=True)
    assert refused.value.kind == "platform_daily_cap_reached"
    assert await _per_call_holds(org_id) == []
    await call_reserve._platform_reserve(
        _call(org_id, estimate=400), caller, CallMeta(tags={"user": "u1"}), "tagged-2",
        allow_allowance=True)
    assert await _per_call_holds(org_id) == ["tagged-2"]


async def test_charges_still_queued_after_the_switch_is_off_count_toward_the_cap(
        org_id, store, monkeypatch):
    """A day's cap of charges waits to be folded, the allowance is switched off, and its hold
    is gone. The exact path must not admit the cap a second time."""
    caller = await _caller(org_id)
    caller.org.daily_cap_micro = CHUNK
    epoch = await runtime.take(org_id, CHUNK, daily_cap_micro=CHUNK)
    await _finish(org_id, "spent-the-cap", epoch, CHUNK, billable=True)
    await _move_hold_to_yesterday(org_id)
    async with session_maker() as db:
        assert await allowance.committed_today(db, org_id) == CHUNK, "counted once"
    monkeypatch.setattr(get_settings(), "money_allowance_org_ids", [])
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(_call(org_id), caller, call_ref="after-1")
    assert refused.value.kind == "platform_daily_cap_reached"
    async with session_maker() as db:  # the hold is closed without folding: charges orphaned
        await db.execute(update(Hold).where(Hold.org_id == org_id).values(amount_micro=0))
        await db.execute(update(Org).where(Org.id == org_id).values(
            balance_micro=Org.balance_micro + CHUNK))
        await db.commit()
    with pytest.raises(ReservationFailed):
        await call_reserve._platform_reserve(_call(org_id), caller, call_ref="after-2")
    assert await _per_call_holds(org_id) == []


# ---- the real store ----------------------------------------------------------------------------
@pytest.mark.skipif(not os.environ.get("TREG_TEST_KV_URL"),
                    reason="set TREG_TEST_KV_URL to a scratch Redis")
async def test_many_calls_at_once_on_a_real_store_are_each_charged_once(org_id, monkeypatch):
    """The whole path against the real counter: concurrent reserves across refills, a mix of
    charged, released and cancelled calls, then the sweep. Every charged call is in the ledger
    once and all other money is back in the balance."""
    real = kv.RedisStore(os.environ["TREG_TEST_KV_URL"])
    monkeypatch.setattr(kv, "store", lambda: real)
    monkeypatch.setattr(kv, "configured", lambda: True)
    monkeypatch.setattr(runtime, "_refused_until", {})
    monkeypatch.setattr(runtime, "_charges", runtime._ChargeWriter())
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", 20_000)
    monkeypatch.setattr(runtime, "_refreshing", {})
    caller = await _caller(org_id)

    in_flight = asyncio.Semaphore(40)  # a scratch Redis accepts few connections

    async def one(index: int) -> int:
        async with in_flight:
            mk = _call(org_id)
            await call_reserve._platform_reserve(
                mk, caller, call_ref=f"real-{index}", allow_allowance=True)
            assert mk.allowance_epoch, "the allowance served the call"
            await asyncio.sleep(0)
            if index % 10 == 0:
                await call_settle._finish_cancelled_call(None, mk, f"real-{index}")
                return 0
            if index % 7 == 0:
                return (await call_settle._platform_settle(mk, None, reason="network"))[0]
            return (await call_settle._platform_settle(mk, 200, observed_override=450))[0]

    try:
        charged = await asyncio.gather(*(one(index) for index in range(300)))
        paid = [amount for amount in charged if amount]
        assert set(paid) == {450} and len(paid) == sum(
            1 for index in range(300) if index % 10 and index % 7)
        # A refill asked for ahead of the deadline moves the deadline on when it lands.
        await asyncio.gather(*runtime._refreshing.values())
        await _age_heartbeat(org_id, allowance_sweep.idle_after_s() + 5)
        assert await allowance_sweep.sweep_once(session_maker) == 1
        assert await _state(org_id) == (GRANT - 450 * len(paid), 0)
        async with session_maker() as db:
            settles = [entry.call_id for entry in await ledger.entries_of(db, org_id, limit=1000)
                       if entry.kind == "settle"]
            assert (await db.execute(select(CallCharge))).first() is None
        assert len(settles) == len(set(settles)) == len(paid)
        assert await real.allowance_take(org_id, 1) == 0
    finally:
        await real._client.delete(kv._allowance_key(org_id), runtime.money_key(org_id))
        await real.aclose()


# ---- refilling ahead of the deadline -----------------------------------------------------------
async def test_a_call_near_the_deadline_refills_beside_itself_and_keeps_its_take(
        org_id, store, monkeypatch):
    """Calls after it must not find the counter lapsed and wait for a refill, or leave for the
    exact path."""
    assert await runtime.take(org_id, 100), "no counter yet: this call refills in line"
    first_deadline, refills = store.until_ms, runtime.refills(org_id)
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    await asyncio.sleep(0.01)
    assert await runtime.take(org_id, 100)
    assert runtime.refills(org_id) == refills, "the call did not wait for the refill"
    await runtime._refreshing[org_id]
    assert runtime.refills(org_id) == refills + 1 and store.until_ms > first_deadline
    assert store.counters[org_id]["avail"] == CHUNK and store.leases == {}
    assert await _state(org_id) == (GRANT - CHUNK - 200, CHUNK + 200)


async def test_a_counter_running_low_is_refilled_before_it_is_empty(org_id, store, monkeypatch):
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 0, "low_micro": CHUNK // 4})
    assert await runtime.take(org_id, CHUNK // 2)
    assert org_id not in runtime._refreshing
    assert await runtime.take(org_id, CHUNK // 2 - 100)
    await runtime._refreshing[org_id]
    assert store.counters[org_id]["avail"] == CHUNK


async def test_a_refill_ahead_of_the_deadline_waits_for_a_fold_to_give_up_the_lease(
        org_id, store, monkeypatch):
    assert await runtime.take(org_id, 100)
    refills = runtime.refills(org_id)
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    store.leases[runtime.money_key(org_id)] = "a fold"
    assert await runtime.take(org_id, 100)
    await asyncio.sleep(0.1)
    assert not runtime._refreshing[org_id].done() and runtime.refills(org_id) == refills
    del store.leases[runtime.money_key(org_id)]
    await runtime._refreshing[org_id]
    assert runtime.refills(org_id) == refills + 1


async def test_a_call_waits_for_the_lease_a_fold_holds_instead_of_taking_its_own_hold(
        org_id, store):
    """A fold batch keeps the lease for as long as its transaction runs. A call that finds the
    counter lapsed meanwhile refills once the fold lets go."""
    assert await runtime.take(org_id, 100)
    store.expire()
    key = runtime.money_key(org_id)
    store.leases[key] = "a fold"

    async def fold_ends():
        await asyncio.sleep(0.5)
        del store.leases[key]

    ending = asyncio.create_task(fold_ends())
    assert await runtime.take(org_id, 100), "taken from the allowance after the fold"
    await ending
    assert runtime.refills(org_id) == 2 and store.leases == {}


async def test_a_call_gives_up_on_a_lease_held_too_long(org_id, store, monkeypatch):
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.05)
    assert await runtime.take(org_id, 100)
    store.expire()
    store.leases[runtime.money_key(org_id)] = "someone slow"
    assert await runtime.take(org_id, 100) is None


@pytest.mark.skipif(infra_db._is_sqlite, reason="timed against a database that takes writers at once")
async def test_steady_calls_stay_on_the_allowance_while_folds_keep_the_lease(
        org_id, store, monkeypatch):
    """A counter that lapses every second and calls that never stop: the shape that once sent
    every call to the exact path, where the refill then queued behind them. No call after the
    first may leave the allowance."""
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    monkeypatch.setattr(get_settings(), "money_allowance_fresh_s", 1)
    refill, in_line = runtime._refill, [0]

    async def counted_refill(*args):
        # By the task that runs it: a refill beside a call is its own task, and an in-line one
        # runs in its caller's, whatever else is going on at that moment.
        in_line[0] += asyncio.current_task() not in runtime._refreshing.values()
        return await refill(*args)

    monkeypatch.setattr(runtime, "_refill", counted_refill)
    stop, left, served = time.monotonic() + 3.5, [], [0]

    async def caller(name: int) -> None:
        index = 0
        while time.monotonic() < stop:
            epoch = await runtime.take(org_id, 100)
            if epoch is None:
                left.append((name, index))
            else:
                served[0] += 1
                await _finish(org_id, f"steady-{name}-{index}", epoch, 100, billable=True)
            index += 1
            await asyncio.sleep(0.005)

    loop = asyncio.create_task(allowance_sweep.worker(fold_every_s=0.05))
    try:
        await asyncio.gather(*(caller(name) for name in range(12)))
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    await asyncio.gather(*runtime._refreshing.values())
    assert left == [] and served[0] > 100, (len(left), served[0])
    assert await _queued(org_id) < served[0] / 2, "the background loop kept applying the queue"
    assert in_line == [1], "only the first call, which found no counter, refilled in line"
    assert runtime.refills(org_id) >= 4, "each window asked for its own refill"
    balance, hold = await _state(org_id)
    assert store.counters[org_id]["avail"] <= hold


async def test_a_refill_beside_a_large_call_does_not_set_that_calls_amount_aside_again(
        org_id, store, monkeypatch):
    """The call that asked was served. What it cost says nothing about the next call."""
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    assert await runtime.take(org_id, 2_500_000)
    await runtime._refreshing[org_id]
    assert store.counters[org_id]["avail"] == CHUNK
    assert await _state(org_id) == (GRANT - 2_500_000 - CHUNK, 2_500_000 + CHUNK)


async def test_a_refill_beside_a_call_that_the_balance_cannot_pay_for_keeps_the_counter(
        org_id, store, monkeypatch):
    """Nothing is added, and nothing is taken away: the allowance still serves what it holds,
    and the call in flight can still give its money back to it."""
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    epoch = await runtime.take(org_id, 4_250_000)
    await runtime._refreshing[org_id]
    assert await _state(org_id) == (GRANT - 4_250_000, 4_250_000)
    assert runtime._refused_until.get(org_id, 0) < time.monotonic()
    await _finish(org_id, "cancelled", epoch, 4_250_000, billable=False)
    assert store.counters[org_id]["avail"] == 4_250_000
    assert await runtime.take(org_id, 800_000), "the team's money is all still within reach"


async def test_auto_top_up_is_asked_after_a_refill_that_commits_beside_the_call(
        org_id, store, monkeypatch):
    asked = []

    async def after_refill():
        asked.append(runtime.refills(org_id))

    assert await runtime.take(org_id, 100, after_refill=after_refill)
    assert asked == [], "an in-line refill shows in the count around the take"
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    assert await runtime.take(org_id, 100, after_refill=after_refill)
    assert asked == []
    await runtime._refreshing[org_id]
    await asyncio.gather(*runtime._after_refills)
    assert asked == [2] and store.leases == {}, "asked with the lease already given up"


async def test_a_reserve_asks_auto_top_up_again_when_its_refill_commits_after_it_returned(
        org_id, store, monkeypatch):
    caller = await _caller(org_id)
    caller.org.autotopup_enabled, caller.org.autotopup_consented_at = True, ledger._now()
    seen = []

    async def note(org):
        seen.append((await _state(org))[0])

    monkeypatch.setattr(call_reserve, "_schedule_autotopup_after", note)
    await call_reserve._platform_reserve(
        _call(org_id), caller, call_ref="first", allow_allowance=True)
    assert seen == [GRANT - CHUNK]
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    await call_reserve._platform_reserve(
        _call(org_id), caller, call_ref="second", allow_allowance=True)
    assert seen == [GRANT - CHUNK], "the refill beside this call has not committed yet"
    await runtime._refreshing[org_id]
    await asyncio.gather(*runtime._after_refills)
    assert seen == [GRANT - CHUNK, GRANT - CHUNK - 1_200], "and is seen once it has"


async def test_a_refill_that_waited_its_turn_keeps_to_the_daily_cap_the_team_has_now(
        org_id, store, monkeypatch):
    """The call that asked saw no cap. The team set one while the refill waited for the lease."""
    assert await runtime.take(org_id, 800_000)
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    key = runtime.money_key(org_id)
    store.leases[key] = "a fold"
    assert await runtime.take(org_id, 1_000), "low now: a refill is asked for, and waits"
    await asyncio.sleep(0.05)
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=CHUNK))
        await db.commit()
    del store.leases[key]
    await runtime._refreshing[org_id]
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK), "nothing past the cap was set aside"


async def test_a_low_counter_asks_again_as_soon_as_a_refill_has_filled_it(
        org_id, store, monkeypatch):
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    in_line = runtime.refills(org_id)
    for amount in (800_000, 800_000, 210_000):
        before = runtime.refills(org_id)
        assert await runtime.take(org_id, amount)
        in_line += runtime.refills(org_id) - before
        if (task := runtime._refreshing.get(org_id)) is not None:
            await task
    assert in_line == 1, "only the first call, which found no counter"
    assert store.counters[org_id]["avail"] == CHUNK - 210_000


async def test_a_slow_auto_top_up_read_does_not_hold_back_the_next_refill(
        org_id, store, monkeypatch):
    reading, release = asyncio.Event(), asyncio.Event()

    async def slow():
        reading.set()
        await release.wait()

    assert await runtime.take(org_id, 100)
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    assert await runtime.take(org_id, 100, after_refill=slow)
    await reading.wait()
    assert runtime.refills(org_id) == 2 and store.leases == {}
    assert org_id not in runtime._refreshing, "the refill is over; only the read is still going"
    assert await runtime.take(org_id, 100), "the new deadline asks, and is heard"
    await runtime._refreshing[org_id]
    assert runtime.refills(org_id) == 3
    release.set()
    await asyncio.gather(*runtime._after_refills)


async def test_an_ask_that_arrives_while_a_refill_is_on_its_way_out_gets_its_own_refill(
        org_id, store, monkeypatch):
    """The refill has published its add and is waiting for the store to confirm the lease is
    given up. A call spends the new money down to the mark, and the store asks this process,
    once. The refill on its way out must not be the reason nobody acts on that."""
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    release, releasing, hold_release = store.release_lease, asyncio.Event(), asyncio.Event()

    async def slow_release(key, token):
        await release(key, token)
        if not releasing.is_set():
            releasing.set()
            await hold_release.wait()

    assert await runtime.take(org_id, 800_000)
    monkeypatch.setattr(store, "release_lease", slow_release)
    await releasing.wait()
    assert store.counters[org_id]["avail"] == CHUNK
    assert await runtime.take(org_id, 800_000)
    hold_release.set()
    await runtime._refreshing[org_id]
    assert store.counters[org_id]["avail"] == CHUNK, "refilled again by the same task"
    refills = runtime.refills(org_id)
    assert await runtime.take(org_id, 210_000)
    assert runtime.refills(org_id) == refills, "no call had to refill in line"


async def test_a_counter_filled_by_a_cancelled_call_asks_again_when_it_next_runs_low(
        org_id, store, monkeypatch):
    monkeypatch.setattr(runtime, "_ahead", _AHEAD)
    key = runtime.money_key(org_id)
    assert await runtime.take(org_id, 10)  # the counter exists; nothing is low yet
    store.leases[key] = "a fold"
    epoch = await runtime.take(org_id, 800_000)
    await _finish(org_id, "cancelled", epoch, 800_000, billable=False)
    del store.leases[key]
    await runtime._refreshing[org_id]
    refills = runtime.refills(org_id)
    assert await runtime.take(org_id, 800_000)
    await runtime._refreshing[org_id]
    assert runtime.refills(org_id) == refills + 1, "asked at once, although the last ask was just now"
    assert await runtime.take(org_id, 210_000)
    assert runtime.refills(org_id) == refills + 1, "no call had to refill in line"


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_refill_waits_for_a_daily_cap_change_that_is_still_open(org_id, store):
    """The team's admin has changed the cap and not committed. A refill that read the row
    without waiting would see the old cap, then wait on the same row to move the balance and
    check only the balance."""
    assert await runtime.take(org_id, 800_000)
    store.expire()
    async with session_maker() as admin:
        await admin.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=CHUNK))
        refill = asyncio.create_task(runtime.take(org_id, 600_000))
        await asyncio.sleep(0.3)
        assert not refill.done(), "waiting for the cap"
        await admin.commit()
    assert await refill is None, "the cap has no room for more"
    assert (await _state(org_id))[0] >= GRANT - CHUNK


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_refill_does_not_wait_for_a_top_up_that_is_waiting_for_it(org_id, store):
    """A top-up inserting a credit block holds a key-share lock on the team's row, from the
    foreign key check, before it updates the balance. A refill that has already written the
    row and then asked for the full row lock to read the cap would wait for the top-up, and
    the top-up for the refill."""
    seen = await _statements(lambda: runtime.take(org_id, 100))
    assert any(" from org " in text and text.endswith("for no key update") for text in seen)
    store.expire()
    async with session_maker() as top_up:
        await top_up.execute(select(Org.id).where(Org.id == org_id).with_for_update(
            read=True, key_share=True))
        assert await asyncio.wait_for(runtime.take(org_id, 100), 5), "the refill went through"


async def test_a_refill_that_fails_does_not_take_a_kept_ask_down_with_it(
        org_id, store, monkeypatch):
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    refill, started, go, calls = runtime._refill, asyncio.Event(), asyncio.Event(), []

    async def first_one_fails(*args):
        calls.append(args)
        if len(calls) == 1:
            started.set()
            await go.wait()
            raise RuntimeError("the database blinked")
        return await refill(*args)

    assert await runtime.take(org_id, 100)
    monkeypatch.setattr(runtime, "_refill", first_one_fails)
    assert await runtime.take(org_id, 100)
    await started.wait()
    runtime._refresh_in_background(org_id, 0, None)  # an ask that arrives meanwhile
    go.set()
    await runtime._refreshing[org_id]
    assert len(calls) == 2 and runtime.refills(org_id) == 2 and store.leases == {}


# ---- a refill sized to the team's spend --------------------------------------------------------
@pytest.fixture
def paced(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "money_allowance_refill_window_s", 30)
    monkeypatch.setattr(settings, "money_allowance_refill_max_micro", 50_000_000)
    monkeypatch.setattr(settings, "money_allowance_refill_balance_percent", 50)


async def test_a_busy_team_is_refilled_to_what_it_spent_over_the_window(org_id, store, paced):
    """600_000 of the first chunk went in two seconds: a reading shorter than half the window
    counts as half of it, so the counter is brought up to twice what it spent."""
    assert await runtime.take(org_id, 600_000), "no reading yet: a chunk, as before"
    assert store.counters[org_id]["avail"] == CHUNK - 600_000
    store.age_pace(org_id, 2)
    assert await runtime.take(org_id, 500_000), "the counter is short: this call refills in line"
    assert store.counters[org_id]["avail"] == 1_200_000 - 500_000
    assert await _state(org_id) == (GRANT - CHUNK - 800_000, CHUNK + 800_000)


class _Asked:
    """The store, noting each operation asked of it."""

    def __init__(self, real) -> None:
        self._real, self.names = real, []

    def __getattr__(self, name):
        operation = getattr(self._real, name)

        async def asked(*args, **kwargs):
            self.names.append(name)
            return await operation(*args, **kwargs)
        return asked


async def test_a_sized_refill_asks_the_store_nothing_a_refill_to_the_chunk_does_not(
        org_id, store, monkeypatch):
    """The pace comes with the state, in the one read a refill makes before its transaction:
    there is no read of its own that could stall while the refill holds the team's lease."""
    asked = []
    for window in (0, 30):
        monkeypatch.setattr(get_settings(), "money_allowance_refill_window_s", window)
        noted = _Asked(store)
        monkeypatch.setattr(kv, "store", lambda noted=noted: noted)
        assert await runtime._refill(org_id, 0, 0)
        asked.append(noted.names)
    assert asked == [["allowance_state", "allowance_add"],
                     ["allowance_state_and_pace", "allowance_add"]]


async def test_with_the_window_off_a_refill_reads_no_pace_and_tops_up_to_the_chunk(org_id, store):
    assert await runtime.take(org_id, 600_000)
    store.age_pace(org_id, 2)
    assert await runtime.take(org_id, 500_000)
    assert store.paces == 0, "the store is asked nothing it was not asked before"
    assert store.counters[org_id]["avail"] == CHUNK - 500_000
    assert await _state(org_id) == (GRANT - CHUNK - 600_000, CHUNK + 600_000)


async def test_a_refill_whose_read_fails_fails_as_a_refill_to_the_chunk_does(
        org_id, store, paced, monkeypatch):
    """The call takes the exact path, as it would on a failed read of the state alone, and
    nothing is kept from the failure: the next refill reads the pace again."""
    assert await runtime.take(org_id, 600_000)
    store.age_pace(org_id, 2)
    read = store.allowance_state_and_pace

    async def unavailable(org_id):
        return None

    monkeypatch.setattr(store, "allowance_state_and_pace", unavailable)
    assert await runtime.take(org_id, 500_000) is None, "the exact path"
    monkeypatch.setattr(store, "allowance_state_and_pace", read)
    assert await runtime.take(org_id, 500_000)
    assert store.counters[org_id]["avail"] == 1_200_000 - 500_000, "sized on the next refill"


async def test_a_sized_refill_leaves_most_of_the_days_room_to_the_exact_path(
        org_id, store, paced, monkeypatch):
    """The exact path's cap check counts all of the allowance hold as spent. A team whose pace
    asks for far more than its daily cap has left gets a quarter of that room, and a call on
    the exact path still fits in the rest."""
    caller = await _caller(org_id)
    async with session_maker() as db:
        await ledger.grant(db, org_id, amount_micro=95_000_000, once=False)
        await db.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=10_000_000))
        await db.commit()
    caller.org.daily_cap_micro = 10_000_000
    monkeypatch.setattr(get_settings(), "money_allowance_refill_balance_percent", 25)
    assert await runtime._refill(org_id, 0, 10_000_000)
    for _ in range(9):
        assert await runtime.take(org_id, 100_000)
    monkeypatch.setattr(runtime, "_sized_target", lambda *args: 27_000_000)
    assert await runtime._refill(org_id, 0, 10_000_000)
    assert (await _state(org_id))[1] == 2_250_000, "a quarter of the 9 USD the day had left"
    async with session_maker() as db:
        await call_reserve._enforce_platform_daily_cap(caller, 2_000_000, db)


async def test_an_exact_path_call_the_balance_alone_cannot_pay_for_gets_the_counter_back(
        org_id, store, paced, monkeypatch, skip_lines):
    """Sized refills can set aside a share of the balance that a call on the exact path does
    not see. Short of it, that call has the counter returned to the balance and tries once
    more; the counter is frozen, so the next call on the allowance refills it first."""
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 600_000)
    store.age_pace(org_id, 2)
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    assert await runtime.take(org_id, 100_000)
    await runtime._refreshing[org_id]
    assert await _state(org_id) == (3_000_000, 2_000_000), "1_300_000 of it on the counter"
    mk = _call(org_id, estimate=3_500_000)
    await call_reserve._platform_reserve(mk, caller, call_ref="exact-1")
    assert mk.call_id == "exact-1" and await _per_call_holds(org_id) == ["exact-1"]
    assert await _state(org_id) == (4_300_000 - 3_500_000, 700_000), "what the takes stand on"
    counter = store.counters[org_id]
    assert counter["avail"] == 0 and counter["frozen"] != counter["thawed"]
    async with session_maker() as db:
        returned = [entry for entry in await ledger.entries_of(db, org_id, limit=100)
                    if entry.kind == "release" and entry.meta.get("allowance")]
    assert [(entry.amount_micro, entry.meta["reason"]) for entry in returned] == [
        (1_300_000, "exact_path_short")]
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(
            _call(org_id, estimate=1_500_000), caller, call_ref="exact-2")
    assert refused.value.status_code == 402, "nothing left to give back: refused as before"
    total = call_reserve._skip_totals["not_allowed"]
    assert (total["calls"], total["held_micro"]) == (2, mk.reserved_micro), (
        "both calls counted; only the hold the retry committed, once")
    assert total["orgs"] == {org_id: [2, mk.reserved_micro]}


async def _counter_of(org_id: int, store, paced_spend: int = 0) -> dict:
    """A counter of 1_000_000 built by a refill, less `paced_spend`; what it holds now."""
    assert await runtime._refill(org_id, 0, 0)
    if paced_spend:
        assert await runtime.take(org_id, paced_spend)
    return dict(store.counters[org_id])


async def _given_back(org_id: int) -> list[int]:
    async with session_maker() as db:
        return [entry.amount_micro for entry in await ledger.entries_of(db, org_id, limit=100)
                if entry.kind == "release" and entry.meta.get("allowance")]


@pytest.mark.parametrize("held", [None, 100_000])
async def test_a_refusal_the_counter_cannot_make_up_reads_it_once_and_asks_for_no_lease(
        org_id, store, paced, monkeypatch, held):
    """No counter, or one holding less than the call is short of: one read, then the call is
    refused as before. A team out of money that keeps calling costs the store nothing more."""
    if held is not None:
        await _counter_of(org_id, store, paced_spend=CHUNK - held)
    noted = _Asked(store)
    monkeypatch.setattr(kv, "store", lambda: noted)
    assert await runtime.give_back_for_exact_path(org_id, 500_000) is False
    assert noted.names == ["allowance_state"]
    assert store.counters.get(org_id, {}).get("avail", 0) == (held or 0)


async def test_a_give_back_is_not_kept_waiting_by_a_refill_that_holds_the_lease(
        org_id, store, paced, monkeypatch):
    before = await _counter_of(org_id, store)
    store.leases[runtime.money_key(org_id)] = "a refill"
    noted = _Asked(store)
    monkeypatch.setattr(kv, "store", lambda: noted)
    began = time.monotonic()
    assert await runtime.give_back_for_exact_path(org_id, 500_000) is False
    assert time.monotonic() - began < 0.1, "asked once, not waited for"
    assert noted.names == ["allowance_state", "acquire_lease"]
    assert store.counters[org_id] == before


@pytest.mark.parametrize("stops", ["error", "cancel"])
async def test_a_release_that_fails_after_the_drop_puts_the_money_back_on_the_frozen_counter(
        org_id, store, paced, monkeypatch, stops):
    """The drop has emptied and frozen the counter, and then the release does not commit: no
    connection in time, a cancel, a statement that errs. The money goes back on that counter,
    which stays frozen, so no call spends it before a refill has read the balance again; the
    next call on the allowance has that refill, and is served."""
    before = await _counter_of(org_id, store)
    close, releasing = allowance.close_allowance_in_transaction, asyncio.Event()

    async def fails(*args, **kwargs):
        releasing.set()
        if stops == "error":
            raise ConnectionError("no connection in time")
        await asyncio.Event().wait()

    monkeypatch.setattr(allowance, "close_allowance_in_transaction", fails)
    giving = asyncio.create_task(runtime.give_back_for_exact_path(org_id, 500_000))
    await releasing.wait()
    if stops == "cancel":
        giving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await giving
    else:
        assert await giving is False
    counter = store.counters[org_id]
    assert counter["avail"] == before["avail"] and counter["frozen"] != counter["thawed"]
    assert await _given_back(org_id) == [] and store.leases == {}
    assert await _state(org_id) == (GRANT - CHUNK, CHUNK), "the hold still has it"
    monkeypatch.setattr(allowance, "close_allowance_in_transaction", close)
    assert await runtime.take(org_id, 100_000), "a refill read the balance, and thawed it"


@pytest.mark.parametrize("failing", ["allowance_state", "acquire_lease"])
async def test_a_store_that_fails_a_give_back_leaves_the_call_refused_as_before(
        org_id, store, paced, monkeypatch, failing):
    """A refusal is never turned into an error of the give-back's own."""
    caller = await _caller(org_id)
    before = await _counter_of(org_id, store)

    async def broken(*args, **kwargs):
        raise ConnectionError("the store went away")

    monkeypatch.setattr(store, failing, broken)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(
            _call(org_id, estimate=4_200_000), caller, call_ref="short")
    assert refused.value.status_code == 402
    assert store.counters[org_id] == before and store.leases == {}


def _admission(gate):
    @contextlib.asynccontextmanager
    async def admit(org_ids, **named):
        await gate()
        yield
    return admit


async def test_a_give_back_that_does_not_get_the_teams_admission_in_time_changes_nothing(
        org_id, store, paced, monkeypatch):
    before = await _counter_of(org_id, store)

    async def waited_out():
        raise runtime.money_admission.AdmissionTimeout("wait_timeout")

    monkeypatch.setattr(runtime.money_admission, "admit", _admission(waited_out))
    assert await runtime.give_back_for_exact_path(org_id, 500_000) is False
    assert store.counters[org_id] == before and store.leases == {}
    assert await _given_back(org_id) == []


async def test_a_give_back_cancelled_before_the_counter_is_emptied_changes_nothing(
        org_id, store, paced, monkeypatch):
    before, waiting = await _counter_of(org_id, store), asyncio.Event()

    async def forever():
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime.money_admission, "admit", _admission(forever))
    giving = asyncio.create_task(runtime.give_back_for_exact_path(org_id, 500_000))
    await waiting.wait()
    giving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await giving
    assert store.counters[org_id] == before and store.leases == {}
    assert await _given_back(org_id) == []


async def test_with_the_window_off_a_call_the_counter_cannot_make_up_is_refused_as_before(
        org_id, store):
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 600_000)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(
            _call(org_id, estimate=4_500_000), caller, call_ref="exact-1")
    assert refused.value.status_code == 402
    assert store.counters[org_id]["avail"] == CHUNK - 600_000, "the counter is left alone"


async def test_with_the_window_off_a_team_whose_balance_sits_in_its_allowance_is_served(
        org_id, store, monkeypatch):
    """The chunk is all a small team has, so the refill moves its whole balance into the
    allowance hold. A call that keeps its own hold (a routed child, an async call) then finds
    the balance at 0: the counter goes back to the balance and the call is served."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 4_000)
    assert await _state(org_id) == (0, GRANT)
    await call_reserve._platform_reserve(_call(org_id, estimate=80_000), caller,
                                         call_ref="routed:r0")
    assert await _per_call_holds(org_id) == ["routed:r0"]
    assert await _state(org_id) == (GRANT - 4_000 - 80_000, 4_000), "what the take stands on"
    assert await _given_back(org_id) == [GRANT - 4_000]


async def _shown(org_id: int, caller: Caller) -> set[int]:
    """Every figure a team is shown as its balance."""
    async with session_maker() as db:
        route = await billing_routes.org_balance(org_id, limit=1, offset=0, caller=caller, db=db)
        assert route["holds"] == []
        state = await billing.billing_state(db, await db.get(Org, org_id))
        summary = await home.summary(db, caller.user.email, caller, teams=1)
        [sheets] = await table.account_teams(db, user_id=caller.user.id, only_org_id=org_id)
        return {await runtime.spendable(db, org_id), route["balance_micro"],
                state["balance_micro"], summary["balance_micro"], sheets["balance_micro"]}


async def test_a_team_whose_balance_sits_in_its_allowance_is_shown_what_it_can_spend(
        org_id, store, monkeypatch):
    """The refill moves the whole balance into the allowance hold and `org.balance_micro`
    reads 0. The route, the dashboard's billing state, the CLI's home and the Sheets panel show
    the balance plus what the counter offers, before the fold and after it; the hold is not a
    call in flight."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    caller = await _caller(org_id)
    epoch = await runtime.take(org_id, 4_000)
    assert await _finish(org_id, "spent", epoch, 4_000, billable=True, actual_micro=3_500) == 3_500
    assert await _state(org_id) == (0, GRANT) and await _queued(org_id) == 1
    assert await _shown(org_id, caller) == {GRANT - 3_500}
    await _fold(org_id)
    assert await _state(org_id) == (0, GRANT - 3_500)
    assert await _shown(org_id, caller) == {GRANT - 3_500}


async def test_what_calls_in_flight_took_and_a_lost_counter_left_behind_are_not_shown(
        org_id, store, monkeypatch):
    """Only what the counter offers now is spendable: a take still in flight is not, and money a
    counter lost with the store left in the hold waits for the idle sweep."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 2_500_000)
    assert await _shown(org_id, caller) == {GRANT - 2_500_000}
    del store.counters[org_id]
    assert await _state(org_id) == (0, GRANT)
    assert await _shown(org_id, caller) == {0}


async def test_a_daily_cap_counting_the_allowance_hold_gives_the_counter_back(
        org_id, store, monkeypatch):
    """The day's committed spend counts all of the allowance hold opened today. A call that
    keeps its own hold would pass the cap but for the money its counter still offers: the
    counter goes back, every check runs again, and the call is served."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=GRANT))
        await db.commit()
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 4_000)
    await call_reserve._platform_reserve(_call(org_id, estimate=80_000), caller,
                                         call_ref="routed:r0")
    assert await _per_call_holds(org_id) == ["routed:r0"]
    assert await _given_back(org_id) == [GRANT - 4_000]


async def test_a_balance_refusal_read_before_another_request_gave_the_counter_back_runs_again(
        org_id, store, monkeypatch):
    """The refusal read the balance before another request gave the counter back: this call's
    own give-back finds nothing left. The balance now covers it, so the reserve runs again."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    caller = await _caller(org_id)
    epoch = await runtime.take(org_id, 4_000)
    assert await runtime._give_back(org_id, epoch) == GRANT - 4_000
    real, seen = ledger.reserve_in_transaction, []

    async def read_before_the_give_back(db, org, *args, **kwargs):
        seen.append(1)
        if len(seen) == 1:
            raise ledger.InsufficientBalance(org, 0, 80_000)
        return await real(db, org, *args, **kwargs)

    monkeypatch.setattr(ledger, "reserve_in_transaction", read_before_the_give_back)
    await call_reserve._platform_reserve(_call(org_id, estimate=80_000), caller,
                                         call_ref="routed:r0")
    assert await _per_call_holds(org_id) == ["routed:r0"] and len(seen) == 2


async def test_a_keyless_wallet_s_reservation_takes_no_allowance(org_id, store, monkeypatch):
    """A keyless wallet's call holds from its team's balance alone: the payment path decided on
    that balance, so no reservation of the call moves it into the allowance."""
    caller = await _caller(org_id)
    taken = []

    async def take(*args, **kwargs):
        taken.append(1)
        return 1

    monkeypatch.setattr(runtime, "take", take)
    monkeypatch.setattr(runtime, "listed", lambda org_id: True)
    token = call_reserve.keyless_payer.set(True)
    try:
        await call_reserve._platform_reserve(_call(org_id, estimate=1_000), caller,
                                             allow_allowance=True, call_ref="keyless")
    finally:
        call_reserve.keyless_payer.reset(token)
    assert taken == [] and await _per_call_holds(org_id) == ["keyless"]


async def test_a_cap_refusal_read_before_another_request_gave_the_counter_back_runs_again(
        org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=GRANT))
        await db.commit()
    caller = await _caller(org_id)
    epoch = await runtime.take(org_id, 4_000)
    assert await runtime._give_back(org_id, epoch) == GRANT - 4_000
    real, seen = call_reserve._enforce_platform_daily_cap, []

    async def read_before_the_give_back(caller, add_micro, db):
        seen.append(1)
        if len(seen) == 1:
            raise ReservationFailed("platform_daily_cap_reached", status_code=429, detail={
                "error": "platform_daily_cap_reached", "spent_today_micro": GRANT,
                "daily_cap_micro": GRANT, "estimated_cost_micro": add_micro})
        return await real(caller, add_micro, db)

    monkeypatch.setattr(call_reserve, "_enforce_platform_daily_cap", read_before_the_give_back)
    await call_reserve._platform_reserve(_call(org_id, estimate=80_000), caller,
                                         call_ref="routed:r0")
    assert await _per_call_holds(org_id) == ["routed:r0"] and len(seen) == 2


async def test_a_balance_an_overrun_left_below_zero_takes_the_counter_back_for_a_free_call(
        org_id, store, monkeypatch):
    """An overrun left the balance below zero, so a reserve of nothing fails. The counter makes
    that up: it goes back to the balance, which `onto_balance` reads unclamped."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    assert await runtime.take(org_id, 1_000)
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=-10))
        await db.commit()
    assert await runtime.onto_balance(org_id, 0) is True
    assert await _given_back(org_id) == [GRANT - 1_000]


async def test_a_counter_that_cannot_be_given_back_is_no_confirmed_shortfall(
        org_id, store, monkeypatch):
    """The balance is short and the counter holds the money, but another request holds the
    team's money lease past the wait: `onto_balance` refuses, the money left where it is."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.01)
    assert await runtime.take(org_id, 1_000)

    async def held(*args, **kwargs):
        return "held"

    monkeypatch.setattr(store, "acquire_lease", held)
    assert await runtime.onto_balance(org_id, 50_000) is False
    assert await _given_back(org_id) == []


async def test_a_hub_price_hold_takes_the_counter_back_when_the_balance_is_short(
        org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 4_000)
    parent = SimpleNamespace(input=SimpleNamespace(caller=caller), meta=None)
    tool = SimpleNamespace(org_id=org_id + 1, tool_id="maker/tool", version=1)
    assert await hub_runner._reserve_price(parent, tool, "run-1", 80_000) == 80_000
    assert await _per_call_holds(org_id) == ["run-1:price"]
    assert await _given_back(org_id) == [GRANT - 4_000]


def _moved_by_another(store, org_id: int, move) -> asyncio.Task:
    """Another request holds the team's money lease and moves its money, then lets go."""
    key = runtime.money_key(org_id)
    store.leases[key] = "another request"

    async def run():
        await asyncio.sleep(0.05)
        await move()
        del store.leases[key]

    return asyncio.create_task(run())


async def test_credit_another_request_is_giving_back_is_read_once(org_id, store, monkeypatch):
    """Calls in flight hold most of the hold, and another request is giving the rest of the
    counter back to the balance. The reading waits for its lease, so the money is counted once,
    where it landed."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    epoch = await runtime.take(org_id, GRANT - 100_000)

    async def give_back():
        assert await runtime._give_back(org_id, epoch) == 100_000

    moving = _moved_by_another(store, org_id, give_back)
    assert await runtime.reach(org_id, 150_000) == runtime.Reach(100_000, True)
    await moving


async def test_a_team_whose_money_is_not_there_is_answered_without_the_store(
        org_id, store, monkeypatch):
    """Money nowhere near the amount, or a team off the allowance: one reading of the database,
    no lease, no counter."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    assert await runtime.take(org_id, 1_000)
    noted = _Asked(store)
    monkeypatch.setattr(kv, "store", lambda: noted)
    assert await runtime.reach(org_id, 2 * GRANT) == runtime.Reach(0, True)
    monkeypatch.setattr(get_settings(), "money_allowance_excluded_org_ids", [org_id])
    assert await runtime.reach(org_id, 1_000) == runtime.Reach(0, True)
    assert noted.names == []


async def test_a_run_short_of_credit_inside_its_session_runs_again_with_the_confirmed_answer(
        org_id, store, monkeypatch):
    """The run's check inside its session never reads the two stores: it asks for the credit to
    be confirmed, and `reach` does that outside it. The run then takes the answer; money that is
    not there is refused after one run, and money that could not be confirmed says so."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.05)
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 1_000)
    runs = []

    @runtime.gives_counter_back
    async def start(caller, need):
        async with session_maker() as db:
            await ledger.balance_of(db, caller.org_id)
            runs.append(runtime.short_of(caller.org_id, need))
            if runs[-1]:
                raise runtime.CreditShort(need, ValueError("not enough"), LookupError("moving"))
        return "started"

    assert await start(caller, 50_000) == "started"
    assert runs == [True, False]
    runs.clear()
    with pytest.raises(ValueError):
        await start(caller, 2 * GRANT)
    assert runs == [True], "nothing makes it up: refused without a second run"
    runs.clear()
    store.leases[runtime.money_key(org_id)] = "a refill"
    with pytest.raises(LookupError):
        await start(caller, 50_000)
    assert runs == [True]


async def test_a_quote_shows_what_the_team_can_spend_or_where_its_money_sits(
        org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    monkeypatch.setattr(runtime, "_REFILL_WAIT_S", 0.05)
    assert await runtime.take(org_id, 1_000)
    assert await runtime.balance_for(org_id, 0, 10_000) == GRANT - 1_000
    assert await runtime.balance_for(org_id, GRANT - 1_000, 2 * GRANT) == GRANT - 1_000, (
        "short of the need: the quote's own figure, with what the counter offers")
    store.leases[runtime.money_key(org_id)] = "a refill"
    assert await runtime.balance_for(org_id, 0, 10_000) == GRANT, (
        "while another request holds the lease: the team's money wherever it sits, for the "
        "start to confirm")


async def test_the_sheets_teams_end_their_read_before_the_store_is_asked(
        org_id, store, monkeypatch):
    caller = await _caller(org_id)
    offers = runtime.counter_offers
    async with session_maker() as db:
        async def asked(org_ids):
            assert not db.in_transaction(), "the session keeps no connection over the store read"
            return await offers(org_ids)
        monkeypatch.setattr(runtime, "counter_offers", asked)
        [team] = await table.account_teams(db, user_id=caller.user.id, only_org_id=None)
    assert team["org_id"] == org_id and team["balance_micro"] == GRANT


async def test_a_team_off_the_allowance_is_not_shown_what_its_counter_holds(
        org_id, store, monkeypatch):
    """No call of a team taken off the allowance takes from its counter, so what the counter
    holds is not spendable until the idle sweep returns it."""
    monkeypatch.setattr(get_settings(), "money_allowance_chunk_micro", GRANT)
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 1_000)
    monkeypatch.setattr(get_settings(), "money_allowance_excluded_org_ids", [org_id])
    assert await _shown(org_id, caller) == {0}


async def test_the_daily_cap_counts_a_call_with_the_platform_margin(org_id, store, monkeypatch):
    """The day's committed spend counts holds as they are taken, margin applied, so a call is
    checked against the cap at that same figure: what a give-back must free, and what the
    retry admits, are the margin-applied amount."""
    monkeypatch.setattr(get_settings(), "platform_margin", 0.5)
    cap = CHUNK + 100_000
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(daily_cap_micro=cap))
        await db.commit()
    caller = await _caller(org_id)
    assert await runtime.take(org_id, 4_000)
    await call_reserve._platform_reserve(_call(org_id, estimate=100_000), caller,
                                         call_ref="routed:r0")
    assert await _per_call_holds(org_id) == ["routed:r0"]
    assert await _given_back(org_id) == [CHUNK - 4_000]
    async with session_maker() as db:
        assert await allowance.committed_today(db, org_id) == 4_000 + 150_000 <= cap


async def test_a_team_that_stopped_calling_is_refilled_to_the_chunk_again(org_id, store, paced):
    assert await runtime.take(org_id, 600_000)
    store.age_pace(org_id, 3_600)
    assert await runtime.take(org_id, 500_000)
    assert store.counters[org_id]["avail"] == CHUNK - 500_000


async def test_a_refill_ahead_of_the_deadline_is_sized_to_the_pace_too(
        org_id, store, paced, monkeypatch):
    assert await runtime.take(org_id, 600_000)
    store.age_pace(org_id, 2)
    monkeypatch.setattr(runtime, "_ahead", lambda: {"ahead_ms": 3_600_000, "low_micro": 0})
    assert await runtime.take(org_id, 100_000), "served; it asks for a refill beside itself"
    await runtime._refreshing[org_id]
    # Twice the 700_000 it spent would be 1_400_000 on the counter; the hold, 1_000_000 before,
    # may carry half of the 4_000_000 balance, so the counter is brought up to 1_300_000.
    assert store.counters[org_id]["avail"] == 1_300_000
    assert await _state(org_id) == (GRANT - CHUNK - 1_000_000, CHUNK + 1_000_000)


# ---------------------------------------------------------------------------------------------
# A routed child on the allowance: it takes like a direct call, its parent finishes the take.

async def _routed_child(org_id: int, call_ref: str = "root:r1", pending: list | None = None,
                        tags: dict | None = None) -> MarketplaceCall:
    caller, mk = await _caller(org_id), _call(org_id, deferred=[] if pending is None else pending,
                                              routed_allowance=True)
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags=tags or {}), call_ref,
                                         allow_allowance=True)
    return mk


@pytest.mark.parametrize(("call_ref", "reason"), [
    ("root:r1", None), ("root:v", None), ("root:v:r2", None), ("root:u:r3", None),
    ("root:r1:overflow", "child_call:overflow"), ("root:r1:p2", "child_call:other"),
    ("run:s3", "child_call:hub_step"), ("run:s3:r1", "child_call:routed"),
])
async def test_a_routed_child_whose_root_allows_it_is_judged_as_a_direct_call(
        org_id, store, call_ref, reason):
    caller = await _caller(org_id)
    mk = _call(org_id, deferred=[], routed_allowance=True, reserved_micro=600)
    assert call_reserve._allowance_skip(mk, caller, CallMeta(tags={}), call_ref, True) == reason
    assert call_reserve._allowance_skip(mk, caller, CallMeta(tags={"user": "u1"}), call_ref,
                                        True) == (reason or "tagged")


async def test_a_spend_capped_routed_child_keeps_its_hold_so_its_sibling_sees_it(
        org_id, store, tagged_on):
    cap = ledger.with_margin(600) * 3 // 2
    async with session_maker() as db:
        db.add(TagBudget(org_id=org_id, dim="customer", val="c1", daily_cap_micro=cap))
        await db.commit()
    caller = await _caller(org_id)
    meta = await _tag_meta(caller, {"customer": "c1"})
    assert (meta.tag_limited, meta.tag_counted) == (True, False)
    first = _call(org_id, deferred=[], routed_allowance=True)
    assert call_reserve._allowance_skip(first, caller, meta, "root:r1", True) == "tag_budget"
    await call_reserve._platform_reserve(first, caller, meta, "root:r1", allow_allowance=True)
    assert first.allowance_epoch is None and await _per_call_holds(org_id) == ["root:r1"]
    second = _call(org_id, deferred=[], routed_allowance=True)
    with pytest.raises(ReservationFailed) as refused:
        await call_reserve._platform_reserve(second, caller, meta, "root:r2", allow_allowance=True)
    assert refused.value.detail["error"] == "tag_spend_cap_reached"


async def test_a_routed_child_whose_root_does_not_allow_it_keeps_its_hold(org_id, store):
    caller, mk = await _caller(org_id), _call(org_id, deferred=[])
    await call_reserve._platform_reserve(mk, caller, CallMeta(tags={}), "root:r1",
                                         allow_allowance=True)
    assert mk.allowance_epoch is None and await _per_call_holds(org_id) == ["root:r1"]


async def test_a_billed_routed_child_leaves_its_take_for_the_parent(org_id, store):
    pending: list = []
    mk = await _routed_child(org_id, pending=pending)
    assert mk.allowance_epoch and await _per_call_holds(org_id) == []
    before = store.counters[org_id]["avail"]
    charged, _ = await call_settle._platform_settle(mk, 200)
    assert charged == 600 and mk.allowance_epoch is None
    assert [(d.call_id, d.billable, d.epoch is not None) for d in pending] == [("root:r1", True, True)]
    assert await _queued(org_id) == 0 and store.counters[org_id]["avail"] == before
    assert not mk.allowance_charged


async def test_a_routed_child_that_bills_nothing_gives_its_take_back_at_once(org_id, store):
    pending: list = []
    mk = await _routed_child(org_id, pending=pending)
    assert await call_settle._platform_settle(mk, None) == (0, None)
    assert pending == [] and store.counters[org_id]["avail"] == CHUNK


@pytest.mark.parametrize("answered", [True, False])
async def test_the_parent_charges_its_children_s_takes_only_when_it_answers(
        org_id, store, answered):
    pending: list = []
    for ref in ("root:r1", "root:r2"):
        await call_settle._platform_settle(await _routed_child(org_id, ref, pending), 200)
    assert await call_settle.close_deferred(pending, charge=answered) == (1200 if answered else 0)
    if answered:
        await runtime._charges._task
    assert pending == []
    assert await _queued(org_id) == (2 if answered else 0)
    assert store.counters[org_id]["avail"] == (CHUNK - 1200 if answered else CHUNK)


async def test_an_unbilled_child_s_take_is_given_back_when_the_parent_answers(org_id, store):
    pending: list = []
    await call_settle._platform_settle(await _routed_child(org_id, "root:r1", pending), 200)
    pending[0].billable = False  # route._unbill: the child timed out after its settle
    assert await call_settle.close_deferred(pending, charge=True) == 0
    assert await _queued(org_id) == 0 and store.counters[org_id]["avail"] == CHUNK


async def test_a_take_older_than_a_hold_may_live_is_given_back(org_id, store):
    pending: list = []
    await call_settle._platform_settle(await _routed_child(org_id, "root:r1", pending), 200)
    pending[0].reserved_at -= ledger.hold_ttl_s() + 1
    assert await call_settle.close_deferred(pending, charge=True) == 0
    assert await _queued(org_id) == 0 and store.counters[org_id]["avail"] == CHUNK


async def test_takes_and_holds_close_together(org_id, store, monkeypatch):
    pending: list = []
    await call_settle._platform_settle(await _routed_child(org_id, "root:r1", pending), 200)
    caller, held = await _caller(org_id), _call(org_id, deferred=pending)
    await call_reserve._platform_reserve(held, caller, CallMeta(tags={}), "root:r2",
                                         allow_allowance=True)
    await call_settle._platform_settle(held, 200)
    assert await call_settle.close_deferred(pending, charge=True) == 1200
    await runtime._charges._task
    assert await _queued(org_id) == 1 and await _per_call_holds(org_id) == []


async def test_the_root_s_mark_stays_until_every_child_charge_is_written(org_id, store):
    store.marks.add("root")
    runtime.hold_mark("root")
    pending: list = []
    for ref in ("root:r1", "root:r2"):
        await call_settle._platform_settle(await _routed_child(org_id, ref, pending), 200)
    await call_settle.close_deferred(pending, charge=True, mark="root")
    await runtime.release_mark("root")
    await runtime._charges._task
    assert await _queued(org_id) == 2 and store.marks == set()
    assert runtime._charges._marked == {} and runtime._charges._mark_of == {}


async def test_a_root_s_mark_with_nothing_charged_is_cleared_on_release(org_id, store):
    store.marks.add("root")
    runtime.hold_mark("root")
    pending: list = []
    await call_settle._platform_settle(await _routed_child(org_id, "root:r1", pending), 200)
    await call_settle.close_deferred(pending, charge=False, mark="root")
    assert store.marks == {"root"}, "the parent still holds it"
    await runtime.release_mark("root")
    assert store.marks == set()


async def test_a_nested_routed_close_keeps_the_root_s_mark_and_leaves_its_release_to_the_root(
        org_id, store):
    from types import SimpleNamespace

    from treg.application.call import route as call_route

    store.marks.add("root")
    runtime.hold_mark("root")
    pending: list = []
    await call_settle._platform_settle(await _routed_child(org_id, "root:v:r1", pending), 200)
    nested = SimpleNamespace(routed_root=None, allowance_charged=False)
    seen = []
    submit = runtime._charges.submit

    def spy(charge, use, **kwargs):
        seen.append((charge.call_id, kwargs.get("marked"), kwargs.get("mark_id")))
        return submit(charge, use, **kwargs)
    runtime._charges.submit = spy
    await call_route._close(nested, pending, charge=True, mark="root", release=False)
    assert seen == [("root:v:r1", True, "root")]
    assert store.marks == {"root"} and runtime._charges._marked == {"root": 1}
    await runtime.release_mark("root")
    assert store.marks == set()


@pytest.mark.parametrize("root_allows", [False, True])
async def test_a_free_routed_child_is_holdless_only_when_its_root_lets_children_take(
        org_id, store, monkeypatch, root_allows):
    monkeypatch.setattr(get_settings(), "holdless_free_org_ids", [org_id])
    caller = await _caller(org_id)
    pending: list = []
    mk = _call(org_id, estimate=0, deferred=pending, routed_allowance=root_allows)
    mk.cost_type, mk.settlement_basis = "free", {"amount": {"kind": "estimate"}, "fallback_micro": 0}
    if not root_allows:
        assert not mk.holdless_eligible, "an unmarked keyed root has only its children's holds"
        return
    await call_reserve._platform_reserve(
        mk, caller, CallMeta(tags={}), "root-1:r0", allow_holdless=True, allow_allowance=True)
    assert mk.holdless and mk.allowance_epoch is None
    assert await call_settle._platform_settle(mk, 200, b"{}") == (0, None)
    assert pending == []
    async with session_maker() as db:
        assert (await db.execute(select(LedgerEntry).where(
            LedgerEntry.call_id == "root-1:r0"))).first() is None
        assert await db.get(Hold, "root-1:r0") is None


async def test_a_mark_is_set_only_where_a_stale_claim_reads_it(monkeypatch):
    from treg.application.call import idempotency
    from treg.infra import kv

    store = FakeStore()
    monkeypatch.setattr(kv, "store", lambda: store)
    monkeypatch.setattr(kv, "configured", lambda: False)
    assert await idempotency.mark_in_flight("root-local") is False
    assert store.marks == set()
    monkeypatch.setattr(kv, "configured", lambda: True)
    assert await idempotency.mark_in_flight("root-shared") is True


async def test_a_keyed_free_call_retried_after_a_give_back_still_keeps_a_hold(
        org_id, store, monkeypatch):
    monkeypatch.setattr(get_settings(), "holdless_free_org_ids", [org_id])
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=-1))
        await db.commit()

    async def gave_back(_org_id, _micro):
        return True

    monkeypatch.setattr(runtime, "give_back_for_exact_path", gave_back)
    caller = await _caller(org_id)
    mk = _call(org_id, estimate=0)
    mk.cost_type, mk.settlement_basis = "free", {"amount": {"kind": "estimate"}, "fallback_micro": 0}
    with pytest.raises(ReservationFailed):
        await call_reserve._platform_reserve(
            mk, caller, CallMeta(tags={}), "keyed-free-1", allow_holdless=True,
            allow_allowance=True, mark_in_flight=True)
    assert not mk.holdless, "the retry kept the claim's mark_in_flight, so it never went holdless"
