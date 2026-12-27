"""The balance-empty mark: a team refused for its balance is refused again before the money
queue and the database, for a few seconds at most, and never when the call could be paid."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest
from pydantic import ValidationError
from httpx import AsyncClient
from sqlalchemy import event
from sqlmodel import select

from treg.application.call import allowance as allowance_runtime
from treg.application.call import reserve as call_reserve
from treg.application.call import service as call_service
from treg.application.call.intake import CallMeta
from treg.application.call.types import ReservationFailed
from treg.config import Settings, get_settings
from treg.domain import money as ledger
from treg.infra import db as infra_db
from treg.infra import empty_balance, kv, money_admission
from treg.infra.db import session_maker
from treg.models import CallRecord, Hold

from conftest import drain_background_writes
from test_marketplace_call import EP, platform_on  # noqa: F401 - real call fixture
from test_money_admission import LeaseStore
from test_money_admission_application import _call, _payer, money_db  # noqa: F401
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401

TTL_S = 5


class MarkStore(LeaseStore):
    """The lease store of the admission tests plus the three text calls the mark uses."""

    def __init__(self):
        super().__init__()
        self.texts: dict[str, str] = {}
        self.failing = self.hanging = False
        self.clear_delay_s = 0.0
        self.reads = self.writes = self.clears = 0

    async def get_text(self, key):
        self.reads += 1
        if self.hanging:
            await asyncio.sleep(0.2)  # the store's own limit for optional work
            return None
        if self.failing:
            raise ConnectionError("store down")
        return self.texts.get(key)

    async def set_text(self, key, value, ttl_s):
        self.writes += 1
        if self.hanging:
            await asyncio.sleep(0.2)
            return False
        if self.failing:
            raise ConnectionError("store down")
        assert ttl_s == TTL_S
        self.texts[key] = value
        return True

    async def clear_flag(self, key):
        self.clears += 1
        if self.failing:
            raise ConnectionError("store down")
        await asyncio.sleep(self.clear_delay_s)
        self.texts.pop(key, None)


@pytest.fixture
def store(monkeypatch) -> MarkStore:
    """Production's shape: the mark on, money admission on for every team, one shared store."""
    settings = get_settings()
    monkeypatch.setattr(settings, "money_empty_mark_ttl_s", TTL_S)
    monkeypatch.setattr(settings, "money_admission_enabled", True)
    monkeypatch.setattr(settings, "money_admission_org_ids", [])
    shared = MarkStore()
    monkeypatch.setattr(kv, "configured", lambda: True)
    monkeypatch.setattr(kv, "store", lambda: shared)
    monkeypatch.setattr(money_admission, "_local_loop", None)
    monkeypatch.setattr(money_admission, "_windows", {})
    monkeypatch.setattr(money_admission, "_store_down_until", 0.0)
    monkeypatch.setattr(money_admission, "_current", {})
    monkeypatch.setattr(empty_balance, "_suspects", {})
    return shared


class Work:
    """What one reserve cost: pool checkouts and money-lease requests."""

    def __init__(self, shared: MarkStore):
        self.shared, self.checkouts = shared, 0
        self.engine = session_maker.kw["bind"].sync_engine

    def _checkout(self, *_args):
        self.checkouts += 1

    def __enter__(self):
        self.leases_before = len(self.shared.calls)
        event.listen(self.engine, "checkout", self._checkout)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "checkout", self._checkout)
        self.leases = len(self.shared.calls) - self.leases_before


async def _refused(org_id, caller, amount=2_000, ref="c", **kwargs) -> ReservationFailed:
    with pytest.raises(ReservationFailed) as refusal:
        await call_reserve._platform_reserve(_call(org_id, ref, amount), caller, call_ref=ref,
                                             **kwargs)
    assert refusal.value.kind == "insufficient_balance"
    return refusal.value


async def _settle_clears() -> None:
    await asyncio.gather(*empty_balance._clears)


def test_the_mark_is_off_until_the_setting_names_a_lifetime(monkeypatch):
    monkeypatch.delenv("TREG_MONEY_EMPTY_MARK_TTL_S", raising=False)
    assert Settings(_env_file=None).money_empty_mark_ttl_s == 0


def test_the_lifetime_is_a_few_seconds_at_most():
    assert Settings(_env_file=None, money_empty_mark_ttl_s=10).money_empty_mark_ttl_s == 10
    with pytest.raises(ValidationError):
        Settings(_env_file=None, money_empty_mark_ttl_s=11)


async def test_off_every_refusal_takes_the_database_and_carries_retry_after(money_db, store,
                                                                            monkeypatch):
    monkeypatch.setattr(get_settings(), "money_empty_mark_ttl_s", 0)
    org_id, caller = await _payer("mark-off")
    for n in range(2):
        with Work(store) as work:
            refusal = await _refused(org_id, caller, ref=f"off-{n}")
        assert work.checkouts > 0 and work.leases > 0
        assert refusal.retry_after_s == call_reserve.INSUFFICIENT_BALANCE_RETRY_AFTER_S
    assert store.texts == {} and store.reads == store.writes == 0


async def test_a_refused_team_is_refused_again_with_no_lease_and_no_session(money_db, store):
    org_id, caller = await _payer("mark-fast")
    with Work(store) as first:
        slow = await _refused(org_id, caller, ref="slow")
    assert first.checkouts > 0 and first.leases > 0
    assert store.texts == {empty_balance._key(org_id): "2000:1000"}

    with Work(store) as second:
        fast = await _refused(org_id, caller, ref="fast")
    assert (second.checkouts, second.leases) == (0, 0)
    assert fast.status_code == slow.status_code == 402
    assert fast.detail == slow.detail, "the same body, field for field"
    assert fast.retry_after_s == slow.retry_after_s == TTL_S


async def test_the_way_to_recover_is_read_from_the_caller_with_no_session(money_db, store):
    """The offer to turn auto top-up on reads only the team row the caller already holds: a
    refusal from the mark still opens no session and asks for no lease, and says the same."""
    org_id, caller = await _payer("mark-card")
    caller.org.stripe_customer_id, caller.org.stripe_default_pm = "cus_1", "pm_1"
    slow = await _refused(org_id, caller, ref="slow")
    with Work(store) as work:
        fast = await _refused(org_id, caller, ref="fast")
    assert (work.checkouts, work.leases) == (0, 0)
    assert fast.detail == slow.detail
    assert fast.detail["recovery"]["action"] == "enable_autotopup"


@pytest.mark.parametrize("shown,threshold,held", [
    (None, 500, "above_threshold"), (None, 5_000, None), (1_500, 1_200, None)])
async def test_a_refusal_from_the_mark_says_the_same_about_the_next_refill(
        money_db, store, monkeypatch, shown, threshold, held):
    """The threshold is compared with the balance auto top-up reads, on both roads: money that
    only the allowance offers is shown, and does not stop a refill."""
    org_id, caller = await _payer("mark-refill")
    caller.org.autotopup_enabled, caller.org.autotopup_consented_at = True, ledger._now()
    caller.org.autotopup_threshold_micro = threshold
    if shown is not None:
        async def short(*_args, **_kwargs):
            return allowance_runtime.Onto(False, short=True, shown_micro=shown)
        monkeypatch.setattr(allowance_runtime, "onto_balance_or_short", short)
    slow = await _refused(org_id, caller, ref="slow")
    with Work(store) as work:
        fast = await _refused(org_id, caller, ref="fast")
    assert (work.checkouts, work.leases) == (0, 0)
    assert slow.detail["balance_micro"] == (shown or 1_000)
    assert slow.detail.get("autotopup_held") == held and fast.detail == slow.detail


@pytest.mark.parametrize("amount,can_pass", [(900, True), (1_100, False)])
async def test_a_refusal_says_a_retry_can_pass_while_running_calls_hold_enough(
        money_db, store, amount, can_pass):
    """$0.001 with $0.0004 held by a running call: a call within the whole passes once that hold
    comes back, one above it cannot. The mark's refusal says the same."""
    org_id, caller = await _payer("mark-held")
    async with session_maker() as db:
        await ledger.reserve(db, org_id, "running", 400, call_id="running")
    caller.org.autotopup_enabled, caller.org.autotopup_consented_at = True, ledger._now()
    caller.org.autotopup_threshold_micro = 500
    slow = await _refused(org_id, caller, amount=amount, ref="slow")
    with Work(store) as work:
        fast = await _refused(org_id, caller, amount=amount, ref="fast")
    assert (work.checkouts, work.leases) == (0, 0) and fast.detail == slow.detail
    assert slow.detail["autotopup_held"] == "above_threshold"
    assert slow.detail["retry_can_pass"] is can_pass
    assert ("can pass once calls now running finish" in slow.detail["message"]) is can_pass
    assert ("Retrying now does not help" in slow.detail["message"]) is not can_pass
    async with session_maker() as db:
        await ledger.release(db, "running")
    await _settle_clears()
    if can_pass:
        await call_reserve._platform_reserve(_call(org_id, "again", amount), caller, call_ref="again")
    else:
        await _refused(org_id, caller, amount=amount, ref="again")


async def test_open_holds_are_summed_only_to_say_no_refill_comes(money_db, store, monkeypatch):
    """The sum reads every open hold of the team, so an ordinary refusal does without it, and its
    mark keeps the two figures every server reads. A sum that fails never fails the refusal, and
    rules no retry out."""
    org_id, caller = await _payer("mark-sum")
    asked, unspent = [], allowance_runtime.allowance.unspent

    async def counted(db, team):
        asked.append(team)
        return await unspent(db, team)

    monkeypatch.setattr(allowance_runtime.allowance, "unspent", counted)
    await _refused(org_id, caller, ref="off")
    caller.org.autotopup_enabled, caller.org.autotopup_consented_at = True, ledger._now()
    caller.org.autotopup_threshold_micro = 5_000
    store.texts.clear()
    await _refused(org_id, caller, ref="below")
    assert asked == [] and store.texts == {empty_balance._key(org_id): "2000:1000"}
    caller.org.autotopup_threshold_micro = 500
    store.texts.clear()
    await _refused(org_id, caller, ref="above")
    assert asked == [org_id] and store.texts == {empty_balance._key(org_id): "2000:1000:1000:1000"}

    async def down(db, team):
        raise RuntimeError("statement failed")

    monkeypatch.setattr(allowance_runtime.allowance, "unspent", down)
    store.texts.clear()
    detail = (await _refused(org_id, caller, ref="down")).detail
    assert detail["autotopup_held"] == "above_threshold" and detail["retry_can_pass"] is True
    assert store.texts == {empty_balance._key(org_id): "2000:1000"}


async def test_an_unconfirmed_shortfall_says_nothing_about_refills(money_db, store, monkeypatch):
    """The allowance's money behind a busy lease: the next try may be paid, so the refusal never
    says that no refill comes or that retrying does not help."""
    org_id, caller = await _payer("mark-busy")
    caller.org.autotopup_enabled, caller.org.autotopup_consented_at = True, ledger._now()
    caller.org.autotopup_threshold_micro = 500

    async def busy(*_args, **_kwargs):
        return allowance_runtime.Onto(False, shown_micro=3_000)

    monkeypatch.setattr(allowance_runtime, "onto_balance_or_short", busy)
    for waited in (None, ledger._now() - timedelta(seconds=120)):
        caller.org.autotopup_last_attempt_at = waited
        detail = (await _refused(org_id, caller, ref=f"busy-{waited}")).detail
        assert detail["balance_micro"] == 3_000
        assert "autotopup_held" not in detail and "does not help" not in detail["message"]


async def test_the_refusals_it_answers_never_renew_the_mark(money_db, store):
    """Steady traffic: the mark is written once, by the refusal the database decided, so it ends
    at its own lifetime however many calls it answers, and the next call asks the database."""
    org_id, caller = await _payer("mark-steady")
    await _refused(org_id, caller, ref="first")
    for n in range(50):
        with Work(store) as work:
            await _refused(org_id, caller, ref=f"steady-{n}")
        assert (work.checkouts, work.leases) == (0, 0)
    assert store.writes == 1

    store.texts.clear()  # its lifetime ran out
    with Work(store) as after:
        await _refused(org_id, caller, ref="after")
    assert after.checkouts > 0 and after.leases > 0 and store.writes == 2


async def test_a_call_the_balance_can_still_pay_is_not_refused(money_db, store):
    org_id, caller = await _payer("mark-cheaper")
    await _refused(org_id, caller, amount=2_000, ref="big")
    mk = _call(org_id, "small", 100)
    await call_reserve._platform_reserve(mk, caller, call_ref="small")
    async with session_maker() as db:
        assert (await db.get(Hold, "small")).amount_micro == 100


async def test_a_larger_call_is_refused_from_the_mark_too(money_db, store):
    org_id, caller = await _payer("mark-larger")
    await _refused(org_id, caller, amount=2_000, ref="big")
    with Work(store) as work:
        refusal = await _refused(org_id, caller, amount=5_000, ref="bigger")
    assert (work.checkouts, work.leases) == (0, 0)
    assert refusal.detail["estimated_cost_micro"] == 5_000
    assert refusal.detail["balance_micro"] == 1_000


async def _grant(org_id):
    async with session_maker() as db:
        await ledger.grant(db, org_id, amount_micro=10_000, once=False)
        await db.commit()


async def _topup(org_id):
    async with session_maker() as db:
        await ledger.topup(db, org_id, amount_micro=10_000, payment_ref="pi_mark")
        await db.commit()


async def _release(org_id):
    async with session_maker() as db:
        await ledger.release(db, "held")


async def _settle_with_refund(org_id):
    async with session_maker() as db:
        await ledger.settle(db, "held", 1)


async def _close_allowance(org_id):
    """The allowance hold going back to the balance: the hold is opened first, and the mark
    put back, so the close is the one credit under test."""
    from treg.domain.money import allowance as money_allowance

    await _release(org_id)
    await _settle_clears()
    async with session_maker() as db:
        await money_allowance.refill_allowance_in_transaction(db, org_id, 900)
        await db.commit()
    kv.store().texts[empty_balance._key(org_id)] = "950:100"
    async with session_maker() as db:
        await money_allowance.close_allowance_in_transaction(db, org_id, reason="test")
        await db.commit()


@pytest.mark.parametrize("credit", [_grant, _topup, _release, _settle_with_refund,
                                    _close_allowance])
async def test_every_credit_to_the_balance_clears_the_mark(money_db, store, credit):
    org_id, caller = await _payer(f"mark-{credit.__name__.strip('_')}")
    async with session_maker() as db:
        await ledger.reserve(db, org_id, "test.admission", 900, call_id="held")
    await _refused(org_id, caller, amount=950, ref="short")
    key = empty_balance._key(org_id)
    assert key in store.texts

    await credit(org_id)
    await _settle_clears()
    assert key not in store.texts

    mk = _call(org_id, "paid", 950)
    with Work(store) as work:
        await call_reserve._platform_reserve(mk, caller, call_ref="paid")
    assert work.checkouts > 0, "the call after a credit takes the usual road, and is paid"


async def test_a_credit_that_rolls_back_clears_nothing(money_db, store):
    org_id, caller = await _payer("mark-rollback")
    await _refused(org_id, caller, ref="short")
    await _settle_clears()
    before = store.clears
    async with session_maker() as db:
        await ledger.grant(db, org_id, amount_micro=10_000, once=False)
        await db.rollback()
    await _settle_clears()
    assert empty_balance._key(org_id) in store.texts and store.clears == before


async def test_a_savepoint_release_clears_nothing_and_the_real_commit_clears(money_db, store):
    """`topup` holds a SAVEPOINT open, and the session's commit releases it first: that release
    fires the commit event and has committed nothing."""
    org_id, caller = await _payer("mark-savepoint")
    await _refused(org_id, caller, ref="first")
    await _settle_clears()
    key, before = empty_balance._key(org_id), store.clears
    async with session_maker() as db:
        await ledger.topup(db, org_id, amount_micro=50_000, payment_ref="pi_savepoint")
        await db.run_sync(lambda session: session.get_nested_transaction().commit())
        await _settle_clears()
        assert key in store.texts and store.clears == before
        assert db.sync_session.info[empty_balance._SESSION_KEY] == {org_id}
        await db.commit()
    await _settle_clears()
    assert key not in store.texts and store.clears == before + 1


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs a credit other sessions cannot see yet")
async def test_a_refusal_between_a_savepoint_release_and_the_commit_is_cleared(money_db, store):
    """A refusal the database decides between the savepoint's release and the COMMIT writes a
    mark. The commit's clear must come after it, or a team that just paid is refused for the
    mark's lifetime."""
    org_id, caller = await _payer("mark-savepoint-gap")
    await _refused(org_id, caller, ref="first")
    key = empty_balance._key(org_id)
    async with session_maker() as db:
        await ledger.topup(db, org_id, amount_micro=50_000, payment_ref="pi_savepoint_gap")
        await db.run_sync(lambda session: session.get_nested_transaction().commit())
        await _settle_clears()
        store.texts.clear()
        await _refused(org_id, caller, ref="between")  # the top-up is not visible yet
        assert key in store.texts
        await db.commit()
    await _settle_clears()
    assert key not in store.texts
    empty_balance.suspect(org_id)  # as a process that did not commit the top-up
    with Work(store) as work:
        await call_reserve._platform_reserve(_call(org_id, "paid", 2_000), caller,
                                             call_ref="paid")
    assert work.checkouts > 0


async def test_a_savepoint_rollback_keeps_the_credit_made_before_it(money_db, store):
    org_id, caller = await _payer("mark-nested-rollback")
    await _refused(org_id, caller, ref="first")
    async with session_maker() as db:
        await ledger.grant(db, org_id, amount_micro=50_000, once=False)
        nested = await db.begin_nested()
        await nested.rollback()
        await db.commit()
    await _settle_clears()
    assert empty_balance._key(org_id) not in store.texts
    await call_reserve._platform_reserve(_call(org_id, "paid", 2_000), caller, call_ref="paid")


async def test_a_full_rollback_with_a_savepoint_open_clears_nothing(money_db, store):
    org_id, caller = await _payer("mark-full-rollback")
    await _refused(org_id, caller, ref="first")
    await _settle_clears()
    before = store.clears
    async with session_maker() as db:
        await ledger.grant(db, org_id, amount_micro=50_000, once=False)
        await db.begin_nested()
        await db.rollback()
        assert not db.sync_session.info.get(empty_balance._SESSION_KEY)
        await db.commit()
    await _settle_clears()
    assert empty_balance._key(org_id) in store.texts and store.clears == before
    await _refused(org_id, caller, ref="still-short")


async def test_a_refusal_the_database_did_not_confirm_writes_no_mark(money_db, store, monkeypatch):
    """The team's counter may hold the money while its lease is busy: that refusal proves no
    shortfall, so the next call must reach the allowance."""
    async def busy(_org_id, _amount, **_kwargs):
        return allowance_runtime.Onto(False)

    monkeypatch.setattr(allowance_runtime, "onto_balance_or_short", busy)
    org_id, caller = await _payer("mark-unconfirmed")
    await _refused(org_id, caller, ref="one")
    assert store.texts == {}
    with Work(store) as work:
        await _refused(org_id, caller, ref="two")
    assert work.checkouts > 0


async def test_a_failing_store_leaves_every_call_on_the_usual_road_and_then_recovers(
        money_db, store):
    """Fail open, with an exit: under steady calls a store that fails on every read, write and
    clear changes no answer and adds no state; once it answers the mark works, and a credit
    still opens the team's calls."""
    org_id, caller = await _payer("mark-store-down")
    await _refused(org_id, caller, ref="seen")
    store.texts.clear()
    store.failing = True
    for n in range(30):
        with Work(store) as work:
            refusal = await _refused(org_id, caller, ref=f"down-{n}")
        assert work.checkouts > 0
        assert refusal.status_code == 402
    assert store.texts == {}

    store.failing = False
    await _refused(org_id, caller, ref="back")
    with Work(store) as work:
        await _refused(org_id, caller, ref="fast-again")
    assert (work.checkouts, work.leases) == (0, 0)

    await _grant(org_id)
    await _settle_clears()
    await call_reserve._platform_reserve(_call(org_id, "paid", 2_000), caller, call_ref="paid")


async def test_a_credit_whose_clear_is_lost_is_bounded_by_the_lifetime(money_db, store):
    """The credit is committed by a process whose delete is lost. That process stops reading
    the mark at once; another one, which saw the team refused, is the case the lifetime bounds."""
    org_id, caller = await _payer("mark-missed-clear")
    await _refused(org_id, caller, ref="short")
    store.failing = True
    await _grant(org_id)
    await _settle_clears()
    store.failing = False
    assert empty_balance._key(org_id) in store.texts
    empty_balance.suspect(org_id)  # as a process that did not commit the credit
    await _refused(org_id, caller, ref="still-marked")  # the few seconds the lifetime allows
    store.texts.clear()  # its lifetime ran out
    await call_reserve._platform_reserve(_call(org_id, "paid", 2_000), caller, call_ref="paid")


async def test_a_team_this_process_never_saw_refused_costs_no_store_read(money_db, store):
    org_id, caller = await _payer("mark-healthy")
    await call_reserve._platform_reserve(_call(org_id, "ok", 100), caller, call_ref="ok")
    assert store.reads == 0


async def _marked(org_id, caller) -> None:
    await _refused(org_id, caller, ref="short")


async def test_a_tagged_call_is_never_answered_from_the_mark(money_db, store):
    org_id, caller = await _payer("mark-tagged")
    await _marked(org_id, caller)
    with Work(store) as work:
        await _refused(org_id, caller, ref="tagged", meta=CallMeta(tags={"user": "u1"}))
    assert work.checkouts > 0


async def test_a_member_with_a_spend_limit_is_never_answered_from_the_mark(money_db, store):
    org_id, caller = await _payer("mark-member")
    await _marked(org_id, caller)
    caller.membership.daily_spend_cap_micro = 1_000_000
    with Work(store) as work:
        await _refused(org_id, caller, ref="capped")
    assert work.checkouts > 0


async def test_a_keyless_wallet_is_never_answered_from_the_mark(money_db, store):
    org_id, caller = await _payer("mark-keyless")
    await _marked(org_id, caller)
    token = call_reserve.keyless_payer.set(True)
    try:
        with Work(store) as work:
            await _refused(org_id, caller, ref="keyless")
    finally:
        call_reserve.keyless_payer.reset(token)
    assert work.checkouts > 0


async def test_a_purchased_credit_only_endpoint_is_never_answered_from_the_mark(
        money_db, store, monkeypatch):
    org_id, caller = await _payer("mark-purchased")
    await _marked(org_id, caller)
    monkeypatch.setattr(call_reserve, "_purchased_only", lambda _endpoint: True)
    with Work(store) as work, pytest.raises(ReservationFailed) as refusal:
        await call_reserve._platform_reserve(_call(org_id, "video", 2_000), caller,
                                             call_ref="video")
    assert work.checkouts > 0 and refusal.value.kind == "free_credit_excludes_video"


async def test_a_team_with_a_daily_limit_is_never_answered_from_the_mark(money_db, store):
    """The day's limit is checked before the balance, and cheaper calls paid after the mark can
    use the day up: the answer for the marked amount is then the limit's, as without a mark."""
    org_id, caller = await _payer("mark-daily-cap")
    caller.org.daily_cap_micro = 2_500
    await _refused(org_id, caller, amount=2_000, ref="short")
    with Work(store) as same:
        await _refused(org_id, caller, amount=2_000, ref="same")
    assert same.checkouts > 0
    await call_reserve._platform_reserve(_call(org_id, "cheap", 800), caller, call_ref="cheap")
    with pytest.raises(ReservationFailed) as refusal:
        await call_reserve._platform_reserve(_call(org_id, "again", 2_000), caller,
                                             call_ref="again")
    assert refusal.value.kind == "platform_daily_cap_reached"


async def test_a_credit_that_lands_between_the_confirmation_and_the_write_leaves_no_mark(
        money_db, store, monkeypatch):
    """The database confirms the shortfall, a credit commits and its clear finds nothing, then
    the refusal writes its mark. The reserve reads the team's money once more after the write
    and takes the mark back, so the team's next call is paid."""
    org_id, caller = await _payer("mark-race")
    remember = empty_balance.remember

    async def credit_lands_first(team, *figures):
        await _grant(team)
        await _settle_clears()
        await remember(team, *figures)

    monkeypatch.setattr(empty_balance, "remember", credit_lands_first)
    await _refused(org_id, caller, amount=2_000, ref="first")
    monkeypatch.setattr(empty_balance, "remember", remember)
    assert store.writes == 1 and store.texts == {}
    empty_balance.suspect(org_id)  # as a process that did not commit the credit
    with Work(store) as work:
        await call_reserve._platform_reserve(_call(org_id, "paid", 2_000), caller,
                                             call_ref="paid")
    assert work.checkouts > 0


async def test_a_reserve_right_after_a_release_does_not_wait_for_the_delete(money_db, store):
    """A routed call: one child's hold is released and the next child reserves at once, while
    the mark's delete is still on its way to the store. The process that committed the release
    no longer asks the store about the team, so the next child is paid."""
    org_id, caller = await _payer("mark-routed")
    await call_reserve._platform_reserve(_call(org_id, "child-a", 900), caller,
                                         call_ref="child-a")
    await _refused(org_id, caller, amount=900, ref="another-request")
    store.clear_delay_s = 0.05
    async with session_maker() as db:
        await ledger.release(db, "child-a")
    assert empty_balance._key(org_id) in store.texts, "the delete has not landed yet"
    reads = store.reads
    await call_reserve._platform_reserve(_call(org_id, "child-b", 900), caller,
                                         call_ref="child-b")
    assert store.reads == reads
    await _settle_clears()
    assert store.texts == {}


async def test_a_store_that_hangs_costs_a_refused_call_one_short_wait(money_db, store):
    """The read is cut short of the store's own limit, and a call whose read got no answer does
    not ask the same store to write: one wait, not two."""
    org_id, caller = await _payer("mark-hang")
    await _refused(org_id, caller, ref="seen")
    store.texts.clear()
    store.hanging = True
    writes = store.writes
    began = time.monotonic()
    with Work(store) as work:
        await _refused(org_id, caller, ref="hung")
    waited = time.monotonic() - began
    assert work.checkouts > 0 and store.writes == writes
    assert empty_balance._READ_WAIT_S <= waited < empty_balance._READ_WAIT_S + 0.15

    store.hanging = False
    await _refused(org_id, caller, ref="back")
    with Work(store) as work:
        await _refused(org_id, caller, ref="fast-again")
    assert (work.checkouts, work.leases) == (0, 0)


async def test_credits_leave_no_task_and_no_listener_behind(money_db, store):
    from sqlalchemy.orm import Session

    org_id, _caller = await _payer("mark-many-credits")
    await _settle_clears()
    before = store.clears
    for _ in range(100):
        await _grant(org_id)
    await _settle_clears()
    await asyncio.sleep(0)
    assert not empty_balance._clears and store.clears == before + 100
    assert event.contains(Session, "after_commit", empty_balance._committed)
    async with session_maker() as db:
        assert not event.contains(db.sync_session, "after_commit", empty_balance._committed)


async def test_a_zero_price_call_is_never_answered_from_the_mark(money_db, store):
    org_id, caller = await _payer("mark-zero")
    await _marked(org_id, caller)
    store.texts[empty_balance._key(org_id)] = "0:0"
    await call_reserve._platform_reserve(_call(org_id, "free", 0), caller, call_ref="free")


async def _drain(clients: AsyncClient) -> int:
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        await ledger.reserve(db, org_id, "drain", 1_000_000, call_id="drain")
    return org_id


@pytest.fixture
def mark_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "money_empty_mark_ttl_s", TTL_S)
    monkeypatch.setattr(empty_balance, "_suspects", {})


async def test_the_call_answers_the_same_402_and_keeps_its_activity_row(
        clients: AsyncClient, platform_on, mark_on):
    org_id = await _drain(clients)
    slow = await clients.get(f"/call/{EP}?aweme_id=7")
    fast = await clients.get(f"/call/{EP}?aweme_id=7")
    assert slow.status_code == fast.status_code == 402
    assert slow.headers["Retry-After"] == fast.headers["Retry-After"] == str(TTL_S)
    assert slow.json() == fast.json()
    assert await kv.store().get_text(empty_balance._key(org_id)) is not None
    await drain_background_writes()
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).where(
            CallRecord.org_id == org_id, CallRecord.status_code == 402))).scalars().all()
    assert [row.refused_by for row in rows] == ["balance", "balance"]

    async with session_maker() as db:
        await ledger.release(db, "drain")
    await _settle_clears()
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200


async def test_a_call_on_the_team_s_own_key_ignores_the_mark(
        clients: AsyncClient, platform_on, mark_on):
    await _drain(clients)
    for _ in range(2):
        assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 402
    sid = (await clients.post("/secrets", json={"name": "own-key", "value": "OWN"})).json()["id"]
    await clients.post("/tools", json={"name": "our-tikhub", "base_url": "https://api.tikhub.io",
                                       "secret_id": sid})
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and r.json()["auth"] == "Bearer OWN"


async def test_a_routed_call_reports_the_refused_child_as_before(
        clients: AsyncClient, enrichment_on, mark_on, monkeypatch):
    await _drain(clients)
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "tomba": [(200, {"data": {"email": "should-not-run@example.com"}})],
    }, seen))
    answers = [await clients.post(
        f"/call/{ROUTED}", json={"full_name": "Patrick Collison", "domain": "stripe.com"},
        headers={"X-Treg-Route-Prefer": "tomba,findymail"}) for _ in range(2)]
    assert [r.status_code for r in answers] == [402, 402]
    assert answers[0].json() == answers[1].json()
    assert answers[1].json()["detail"]["error"] == "insufficient_balance"
    assert answers[1].headers["Retry-After"] == str(TTL_S)
    assert seen == []
