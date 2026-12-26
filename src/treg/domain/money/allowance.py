"""A team's allowance: money set aside once for many calls, and the charges drawn against it.

The allowance is ONE `Hold` row per team, marked `allowance`. It is opened and topped up by
`reserve` entries and closed by a `release` entry, so the balance invariant counts it like any
other hold. A call that spends from it records a `CallCharge`; folding applies recorded charges
to the credit blocks and writes each call's `settle` entry. Nothing here commits.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import delete, func, text, true, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...config import get_settings
from ...infra import team_guard
from ...infra.money_trace import mark_money, money_stage
from ...models import CallCharge, Hold, LedgerEntry, Org, TagSpend
from . import (
    _add_balance,
    _charge_parts,
    _consume_blocks,
    _day_start,
    _entry,
    _lock_blocks,
    _now,
    _queued_unbacked,
    _spent_today_values,
    with_margin,
)

FOLD_BATCH = 500
log = logging.getLogger("treg.ledger")


def allowance_id(org_id: int) -> str:
    """The id of a team's one allowance hold."""
    return f"allowance:{org_id}"


class Charge(NamedTuple):
    """What one finished call cost. `actual_micro` is the raw provider cost; margin is applied
    here. `None` means the real cost was never learned and charges `reserved_micro`, what the call
    set aside with margin already in it: the rule `settle` follows.

    With `reserved_micro`, whatever the charge exceeds it by is the call's overrun: the hold
    never held that part for this call. Without it the whole charge counts as set aside.

    `epoch` names the allowance hold the call set its money aside from. Only that hold pays for
    it; with another hold in its place by the time the charge is applied, the charge comes out
    of the balance. Without it the charge is paid from whichever hold the team has."""

    call_id: str
    org_id: int
    endpoint_id: str
    actual_micro: int | None
    meta: dict | None = None
    reserved_micro: int | None = None
    epoch: int | None = None


def charged_micro(charge: Charge) -> int:
    """What the team owes for `charge`, margin applied."""
    return max(0, int(charge.reserved_micro or 0) if charge.actual_micro is None
               else with_margin(int(charge.actual_micro)))


async def record_charges(db: AsyncSession, charges: Sequence[Charge]) -> set[str]:
    """Queue finished calls' costs in the caller-owned transaction; return the `call_id`s that
    were new.

    One statement for the whole batch. A `call_id` already queued is skipped, so recording a call
    twice charges it once.
    """
    if not charges:
        return set()
    margin = get_settings().platform_margin
    insert = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
    rows = {}
    for charge in charges:
        amount = charged_micro(charge)
        rows[charge.call_id] = {
            "call_id": charge.call_id, "org_id": charge.org_id,
            "endpoint_id": charge.endpoint_id or "", "amount_micro": amount,
            "overrun_micro": (0 if charge.reserved_micro is None
                              else max(0, amount - int(charge.reserved_micro))),
            "hold_created_at": hold_created_at(charge.epoch),
            "meta": {**(charge.meta or {}), "margin": margin,
                     "observed_micro": (None if charge.actual_micro is None
                                        else int(charge.actual_micro))},
        }
    result = await db.execute(
        insert(CallCharge).values(list(rows.values()))
        .on_conflict_do_nothing(index_elements=[CallCharge.call_id])
        .returning(CallCharge.call_id))
    return set(result.scalars())


class Folded(NamedTuple):
    """One fold: `calls` settle entries written for `charged_micro`, `consumed_micro` of it drawn
    from blocks, and `orphaned` charges dropped because the team they were admitted for is
    gone."""

    calls: int = 0
    charged_micro: int = 0
    consumed_micro: int = 0
    orphaned: int = 0

    @property
    def claimed(self) -> int:
        """How many queue rows this fold took: a full batch means more may be queued."""
        return self.calls + self.orphaned


async def _lock_allowance(db: AsyncSession, org_id: int, *, keeps: bool = False) -> Hold | None:
    """The first row lock every allowance operation takes, before blocks and the org row: the
    order settle uses, and what makes two folds of one team apply their batches one after the
    other (a fold takes it after writing its journal, `fold_charges_in_transaction`).

    `keeps` is for an operation that only updates the row (a fold, a refill): it asks for the
    lock an update takes (NO KEY UPDATE). An operation that may delete the row asks for the full
    lock and takes the hold guard first (`_guard_hold`). Neither waits for a charge writer,
    which locks no hold row."""
    with money_stage(db, "lock_allowance"):
        return (await db.execute(
            select(Hold).where(Hold.id == allowance_id(org_id)).with_for_update(key_share=keeps)
            .execution_options(populate_existing=True))).scalar_one_or_none()


async def fold_charges_in_transaction(db: AsyncSession, org_id: int, *,
                                      limit: int = FOLD_BATCH) -> Folded:
    """Apply up to `limit` of a team's queued charges to its blocks, in the caller's transaction.

    Each charge becomes that call's `settle` entry, stamped with the fold's instant, and its
    queue row is deleted. What the calls set aside comes out of the allowance hold; their
    overruns, and whatever the hold cannot cover (no hold, or one already drained), come
    straight out of the balance, as an overrun does at `settle`. Must run before any other money write in the transaction, and
    once per transaction: a second fold would lock the blocks again (see `_apply_charges`).

    With `money_allowance_fold_journal_first` on, the journal first, the locks after
    (`_journal`): writing a batch's entries is most of a fold's time, and it takes no lock
    another money writer of the team waits for, so several folds of one team run side by side
    and wait for each other only while they apply what they wrote. Off, the hold row first, the
    order earlier builds take, so a process of one folding beside a process of this one waits
    for it rather than deadlocking. Each claims queue rows no other fold has claimed
    (`_claim_charges`). The hold guard, held shared from the first statement, is what a team's
    deletion and a close that deletes the hold take exclusive before anything else of the team,
    so neither can be holding a row this fold goes on to lock; the fold guard, after it, is what
    a drain of the whole queue takes exclusive (`_wait_for_folds`).
    """
    mark_money(db, "fold", org_id=org_id)
    if limit <= 0:
        return Folded()
    with money_stage(db, "lock_allowance"):
        await team_guard.share(db, org_id, guard=team_guard.HOLD_GUARD)
        await team_guard.share(db, org_id, guard=team_guard.FOLD_GUARD)
    if not get_settings().money_allowance_fold_journal_first:
        return await _fold(db, org_id, await _lock_allowance(db, org_id, keeps=True), limit)
    claimed = await _claim_charges(db, org_id, limit)
    if not claimed:
        return Folded()
    journal = await _journal(db, org_id, claimed)
    return await _settle_journal(db, org_id, await _lock_allowance(db, org_id, keeps=True),
                                 journal)


async def _claim_charges(db: AsyncSession, org_id: int, limit: int, *,
                         skip_locked: bool = True) -> list:
    """Take up to `limit` of the team's queued rows out of the queue. A row another transaction
    has claimed is passed over, not waited for: it is that fold's, and a fold waiting on it here
    while it waits on a lock held here would deadlock. A full drain (`_claim_all_charges`) has
    waited for every fold first, and waits for the rows instead.

    The rows are chosen in one statement and deleted by their ids in the next: a locking
    subquery inside the delete can be run again by the plan, and with SKIP LOCKED each run
    finds rows the last one did not, so the delete took more than `limit`."""
    with money_stage(db, "claim_charges"):
        ids = list((await db.execute(
            select(CallCharge.call_id).where(CallCharge.org_id == org_id).limit(limit)
            .with_for_update(skip_locked=skip_locked))).scalars())
        if not ids:
            return []
        return list((await db.execute(
            delete(CallCharge).where(CallCharge.call_id.in_(ids))
            .returning(CallCharge.call_id, CallCharge.endpoint_id, CallCharge.amount_micro,
                       CallCharge.meta, CallCharge.created_at, CallCharge.overrun_micro,
                       CallCharge.hold_created_at))).all())


async def _wait_for_folds(db: AsyncSession, org_id: int) -> None:
    """Wait for every fold of the team in progress and keep new ones out until this transaction
    ends: for a caller that must apply the whole queue (`_claim_all_charges`) before it acts on
    the balance, before it locks the hold row. A fold holds the guard shared from its first
    statement, and the rows it has claimed are its own until it commits; without this a drain
    would pass over them and read a balance they have yet to come out of."""
    with money_stage(db, "lock_allowance"):
        await team_guard.exclusive(db, org_id, guard=team_guard.FOLD_GUARD)


async def _claim_all_charges(db: AsyncSession, org_id: int) -> list:
    claimed: list = []
    while True:
        batch = await _claim_charges(db, org_id, FOLD_BATCH, skip_locked=False)
        claimed.extend(batch)
        if len(batch) < FOLD_BATCH:
            return claimed


async def _fold(db: AsyncSession, org_id: int, hold: Hold | None, limit: int) -> Folded:
    if limit <= 0:
        return Folded()
    return await _apply_charges(db, org_id, hold, await _claim_charges(db, org_id, limit))


async def _apply_charges(db: AsyncSession, org_id: int, hold: Hold | None, claimed: list) -> Folded:
    """Charge everything claimed, locking the team's blocks ONCE.

    A transaction that locked the blocks again later could meet one funded in between, out of
    primary-key order, and deadlock with a settle that already holds it. So a transaction
    applies charges once, whatever number of batches it claimed them in.
    """
    if not claimed:
        return Folded()
    return await _settle_journal(db, org_id, hold, await _journal(db, org_id, claimed))


class _Written(NamedTuple):
    """One claimed charge, its `settle` entry and its tag rows, as `_journal` wrote them."""

    row: Any
    entry: LedgerEntry
    tags: list[TagSpend]


def _settle_meta(row, drawn: int, shortfall: int) -> dict:
    return {**(row.meta or {}), "allowance": True, "settled_micro": row.amount_micro,
            "consumed_micro": drawn, "block_shortfall_micro": shortfall,
            "charged_at": row.created_at.isoformat()}


# The largest amount the ledger's and the tag rows' INTEGER columns hold. A queued charge is
# BIGINT, so `_journal` writes no more than this provisionally; the blocks decide what is drawn.
_ENTRY_MAX_MICRO = 2**31 - 1


async def _journal(db: AsyncSession, org_id: int, claimed: list) -> list[_Written]:
    """Write each claimed charge's `settle` entry and tag rows, stamped with one instant, as if
    the blocks cover all of it (no more than the columns hold), before any lock of the team's
    money is taken: the insert of a batch's entries is most of a fold's time. `_settle_journal`
    corrects, before the commit, the few a shortfall leaves drawing another amount, and the
    instant of a batch whose day ended meanwhile; nobody else sees the rows until then."""
    folded_at = _now()
    written = []
    for row in sorted(claimed, key=lambda row: (row.created_at, row.call_id)):
        provisional = min(row.amount_micro, _ENTRY_MAX_MICRO)
        entry = await _entry(
            db, org_id=org_id, kind="settle", amount_micro=-provisional,
            call_id=row.call_id, endpoint_id=row.endpoint_id, created_at=folded_at,
            meta=_settle_meta(row, provisional, row.amount_micro - provisional))
        # A tagged call's tag rows, settled at once with the entry, as `settle` leaves them.
        tags = [TagSpend(org_id=org_id, dim=dim, val=val, hold_id=row.call_id,
                         amount_micro=provisional, settled=True, created_at=folded_at)
                for dim, val in ((row.meta or {}).get("tags") or {}).items()]
        db.add_all(tags)
        written.append(_Written(row, entry, tags))
    with money_stage(db, "journal"):
        await db.flush()
    return written


async def _settle_journal(db: AsyncSession, org_id: int, hold: Hold | None,
                          written: list[_Written]) -> Folded:
    """Draw what `_journal` wrote from the blocks and the hold, under the team's locks: the
    blocks, then the team's guard (the order a team's deletion takes them in), then the team
    row, which the balance update locks. The rows carry the instant the balance update counts
    the day by: a batch written before midnight UTC and applied after it is stamped again."""
    charged = sum(item.row.amount_micro for item in written)
    blocks = await _lock_blocks(db, {org_id}) if charged > 0 else []
    if not await _lock_team(db, org_id):
        for item in written:
            for row in (item.entry, *item.tags):
                await db.delete(row)
        log.error("allowance_charges_orphaned org_id=%s dropped=%s: the team they were admitted "
                  "for has been deleted", org_id, len(written))
        return Folded(orphaned=len(written))
    now = _now()
    restamp = bool(written) and written[0].entry.created_at.date() != now.date()
    consumed = 0
    for item in written:
        row = item.row
        drawn, shortfall = await _consume_blocks(
            db, org_id, row.amount_micro, row.call_id, row.endpoint_id, blocks=blocks)
        consumed += drawn
        if drawn != -item.entry.amount_micro:
            item.entry.amount_micro = -drawn
            item.entry.meta = _settle_meta(row, drawn, shortfall)
            for tag in item.tags:
                tag.amount_micro = drawn
        if restamp:
            for stamped in (item.entry, *item.tags):
                stamped.created_at = now
    charges = [item.row for item in written]
    # The hold pays for what each of ITS calls set aside and no more. A call's overrun comes out
    # of the balance, as it does at `settle`, and so does all of a call that set its money aside
    # from an earlier hold: this one belongs to the calls it admitted.
    set_aside = sum(row.amount_micro - row.overrun_micro for row in charges
                    if hold is not None and row.hold_created_at in (None, hold.created_at))
    covered = min(set_aside, hold.amount_micro) if hold is not None else 0
    if covered:
        hold.amount_micro -= covered
    # The daily counter holds what settled today plus holds opened today, so the covered part
    # leaves it only when this hold was counted today.
    counted = covered if hold is not None and hold.created_at >= _day_start() else 0
    if covered != consumed or consumed != counted:
        await _add_balance(db, org_id, covered - consumed, spent_delta_micro=consumed - counted)
    return Folded(len(charges), charged, consumed, 0)


async def _lock_team(db: AsyncSession, org_id: int) -> bool:
    """Whether there is still a team to charge, holding it until this transaction ends. A fold
    may write no balance or block change and still write the team's settle entries and tag rows;
    the team's guard, held shared, is what makes a deletion of the team wait for those rows and
    then take them, or makes this fold wait for the deletion and find no team. One lock per fold,
    not per row, and none on the team row itself."""
    with money_stage(db, "lock_team"):
        await team_guard.share(db, org_id)
        return await team_exists(db, org_id)


async def team_exists(db: AsyncSession, org_id: int) -> bool:
    """Whether there is still a team to charge. A charge written late can land after its team
    was deleted; it is then nobody's. (A number is never given to another team: the allowance
    runs only on PostgreSQL.)"""
    return (await db.execute(select(Org.id).where(Org.id == org_id))).first() is not None


def hold_created_at(epoch: int | None) -> datetime | None:
    return None if epoch is None else datetime(1970, 1, 1) + timedelta(microseconds=epoch)


async def holds_behind(db: AsyncSession, org_ids: Sequence[int]) -> dict[int, int]:
    """The epoch of each team's allowance hold, for teams that have one, read under each team's
    hold guard held shared. For the transaction that queues charges, as its first statement: a
    close that deletes the hold takes the guard exclusive first (`_guard_hold`), so it waits for
    this transaction and a charge found to have its own hold here is still applied to that hold,
    or it has committed and one found without it is known to owe the balance.

    No lock on the hold row: a fold or a refill only updates it, takes no guard, and neither
    waits for this transaction nor is waited for. A row lock here, beside those updates, made
    PostgreSQL write a MultiXact per charge write. The epoch read is the row's creation
    instant, which no update changes."""
    if not org_ids:
        return {}
    with money_stage(db, "lock_allowance"):
        for org_id in sorted(set(org_ids)):
            await team_guard.share(db, org_id, guard=team_guard.HOLD_GUARD)
        rows = (await db.execute(
            select(Hold.org_id, Hold.created_at)
            .where(Hold.id.in_([allowance_id(org_id) for org_id in org_ids])))).all()
    return {row.org_id: _epoch_of(row.created_at) for row in rows}


async def _guard_hold(db: AsyncSession, org_id: int) -> None:
    """Wait for every charge write of the team in progress and keep new ones out until this
    transaction ends: for an operation that may delete the team's allowance hold, before it
    locks the hold row or claims a queued charge. A writer holding the guard waits on neither,
    so it cannot be waiting for this transaction."""
    with money_stage(db, "lock_allowance"):
        await team_guard.exclusive(db, org_id, guard=team_guard.HOLD_GUARD)


async def has_queued_charges(db: AsyncSession, org_id: int) -> bool:
    """Whether the team has a charge in the queue that no fold has committed yet."""
    return (await db.execute(select(CallCharge.call_id).where(CallCharge.org_id == org_id)
                             .limit(1))).first() is not None


async def has_allowance(db: AsyncSession, org_id: int) -> bool:
    """Whether the team has an allowance hold. Read in a transaction that has already written
    the team's balance, the answer is exact for that write: a refill that has not committed yet
    waits for the same balance row, and reads it after."""
    return (await db.execute(
        select(Hold.id).where(Hold.id == allowance_id(org_id)))).first() is not None


async def drop_settled_charges(db: AsyncSession, call_ids: Sequence[str]) -> set[str]:
    """Of the calls a rewrite has just queued, the ones that already have a `settle` entry: the
    first attempt's row was committed and has been folded since. Their new rows are taken out
    of the queue again, in the transaction that put them there, so a rewrite never leaves a
    settled call queued: a fold applies every row it claims, and the queue's readers count
    every row, without looking any of them up in the ledger. Returns those calls.

    Only a rewrite can queue a call twice, and a row it has just inserted is its own until it
    commits. The insert waits for a fold of the first row that is still in progress, so the
    settle entry, if there is one, was committed before the insert succeeded.
    """
    if not call_ids:
        return set()
    settled = set((await db.execute(select(LedgerEntry.call_id).where(
        LedgerEntry.call_id.in_(list(call_ids)), LedgerEntry.kind == "settle"))).scalars())
    if settled:
        await db.execute(delete(CallCharge).where(CallCharge.call_id.in_(sorted(settled))))
    return settled


async def settled_micro(db: AsyncSession, org_id: int, call_id: str) -> int | None:
    """What a call's `settle` entry took from the team's credit, or None while it has none."""
    amount = (await db.execute(select(LedgerEntry.amount_micro).where(
        LedgerEntry.call_id == call_id, LedgerEntry.org_id == org_id,
        LedgerEntry.kind == "settle"))).scalars().first()
    return None if amount is None else -int(amount)


class Allowance(NamedTuple):
    """A team's allowance after a refill. `epoch` names this hold row for as long as it exists
    (None when the team has no allowance); a counter kept outside the database carries it, so
    one built for an earlier row is never mistaken for this one's."""

    epoch: int | None
    amount_micro: int
    added_micro: int
    folded: Folded
    # The team's daily cap is already reached by what it has spent today plus what this
    # allowance can still spend: the caller must stop offering the allowance.
    over_cap: bool = False
    # The balance is below zero after the fold (a call cost more than it set aside and the team
    # had no more): nothing was added, and the caller must stop offering the allowance so the
    # exact path's balance gate decides, as it does after an overrun at `settle`.
    overdrawn: bool = False
    # The instant written on the hold until which calls may be admitted against the allowance.
    # The caller publishes exactly this, however late it gets round to it.
    admit_until: datetime | None = None
    # The store has retired this hold's counter and will publish nothing for it again. Nothing
    # was added and its deadline was not moved: the caller stops offering the allowance, and the
    # idle sweep closes the hold when no call can still stand on it.
    retired: bool = False


class TeamNow(NamedTuple):
    """The team's row as a refill reads it, under the lock an update of it takes: its daily cap
    (0 = none) and its balance."""

    daily_cap_micro: int
    balance_micro: int


def paced_target(spent_micro: int, over_ms: int, *, window_s: int, floor_micro: int,
                 ceiling_micro: int) -> int:
    """What a refill sized to the team's spend brings the counter up to: what the counter went
    down by over the last `over_ms`, scaled to `window_s`, never below `floor_micro` and never
    above `ceiling_micro` unless the floor already is.

    A reading shorter than half the window counts as half the window, so a refill at most
    doubles what the counter went down by: a burst raises the target by twice its size at the
    most, and only spend kept up over half a window or more reaches the window.

    The reading runs from the last refill, so it is always recent: while calls come the counter
    is refilled at least every half lifetime, and a team that stopped calling has a reading
    that grows longer while what it spent stays the same, down to the floor."""
    if window_s <= 0 or spent_micro <= 0 or over_ms <= 0:
        return floor_micro
    window_ms = window_s * 1000
    paced = spent_micro * window_ms // max(over_ms, window_ms // 2)
    return max(floor_micro, min(paced, ceiling_micro))


def _epoch(hold: Hold) -> int:
    return _epoch_of(hold.created_at)


def _epoch_of(created_at: datetime) -> int:
    return (created_at - datetime(1970, 1, 1)) // timedelta(microseconds=1)


async def unheld_free(db: AsyncSession, org_id: int) -> int:
    """`org.balance_micro` less what queued charges owe it (`_queued_unbacked`): what a reserve
    meets. Below zero when an overrun is owed, which a reserve of anything, nothing included,
    then cannot pass."""
    return int((await db.execute(
        select(Org.balance_micro - _queued_unbacked(org_id)).where(Org.id == org_id)
    )).scalar() or 0)


async def spendable(db: AsyncSession, org_id: int, *, counter_micro: int = 0,
                    counter_epoch: int | None = None) -> int:
    """The balance a team is shown: what it can spend now. `org.balance_micro` less what its
    queued charges owe the balance (`_queued_unbacked`), plus what its allowance counter offers
    (`counter_micro`, read from the store for `counter_epoch`). A refill moves up to a chunk from
    the balance into the hold, which for a small team is all of it; what the counter still
    offers is the team's to spend, and a call short of money takes it back.

    The rest of the hold is not counted: calls in flight took it, or a counter lost with the
    store left it behind until the idle sweep returns it. A counter built for another hold, or
    showing more than this hold has, counts for nothing beyond the hold."""
    free = await unheld_free(db, org_id)
    offered = 0
    if counter_micro > 0 and counter_epoch:
        hold = (await db.execute(select(Hold.created_at, Hold.amount_micro).where(
            Hold.id == allowance_id(org_id)))).one_or_none()
        if hold is not None and _epoch_of(hold.created_at) == counter_epoch:
            offered = min(int(counter_micro), int(hold.amount_micro))
    return max(0, free + offered)


async def credit_bound(db: AsyncSession, org_id: int) -> int:
    """The team's money wherever it sits: `org.balance_micro` plus its allowance hold, less what
    queued charges have spent, in one statement. Above what it can spend now by what calls in
    flight took and what a lost counter left in the hold; never below it, so money a refill or
    a give-back is moving between the store and the database is inside it. Not a balance to
    show or spend against: below a figure, it says the money is not there at all."""
    from_hold, outright = _charge_parts(org_id)
    queued = func.coalesce(select(func.sum(from_hold + outright)).where(
        CallCharge.org_id == org_id).scalar_subquery(), 0)
    held = func.coalesce(select(Hold.amount_micro).where(
        Hold.id == allowance_id(org_id)).scalar_subquery(), 0)
    bound = (await db.execute(
        select(Org.balance_micro + held - queued).where(Org.id == org_id))).scalar()
    return max(0, int(bound or 0))


async def unspent(db: AsyncSession, org_id: int) -> int:
    """The team's money no call has spent yet: `credit_bound` plus its open call holds, in one
    statement. A hold is money set aside, not money spent: its call may settle for less, or for
    nothing. Not a balance to spend against: the holds are out of every other call's reach."""
    from_hold, outright = _charge_parts(org_id)
    queued = func.coalesce(select(func.sum(from_hold + outright)).where(
        CallCharge.org_id == org_id).scalar_subquery(), 0)
    held = func.coalesce(select(func.sum(Hold.amount_micro)).where(
        Hold.org_id == org_id).scalar_subquery(), 0)
    found = (await db.execute(
        select(Org.balance_micro + held - queued).where(Org.id == org_id))).scalar()
    return max(0, int(found or 0))


async def committed_today(db: AsyncSession, org_id: int) -> int:
    """The most a team can turn out to have spent today from what is already committed: the
    number a daily cap is checked against. One statement.

    Today's counter (`spent_today`) holds what settled today and every hold opened today. Three
    things can still be spent today that it does not hold: an allowance hold opened on an
    earlier day, all of it; what queued charges owe the balance outright (their overruns, and
    all of a charge whose own hold is gone); and what queued charges may take from the hold
    beyond what it has left. All are read from the rows themselves, so the figure is right whether or not the
    team's allowance is switched on. Every queued row is a charge still to be applied: a
    rewrite never leaves a settled call queued (`drop_settled_charges`).
    """
    hold_id = allowance_id(org_id)
    from_hold, outright = _charge_parts(org_id)
    unsettled = (CallCharge.org_id == org_id,)
    row = (await db.execute(select(
        Org.spent_today_micro, Org.spent_today_day,
        select(Hold.amount_micro).where(Hold.id == hold_id).scalar_subquery(),
        select(Hold.created_at).where(Hold.id == hold_id).scalar_subquery(),
        select(func.coalesce(func.sum(from_hold), 0)).where(*unsettled).scalar_subquery(),
        select(func.coalesce(func.sum(outright), 0)).where(*unsettled).scalar_subquery(),
    ).where(Org.id == org_id))).one_or_none()
    if row is None:
        return 0
    spent = int(row[0]) if row[1] == _now().date() else 0
    held, set_aside, overruns = int(row[2] or 0), int(row[4] or 0), int(row[5] or 0)
    earlier_day = held if row[3] is not None and row[3] < _day_start() else 0
    return spent + earlier_day + overruns + max(0, set_aside - held)


async def refill_allowance_in_transaction(
    db: AsyncSession, org_id: int, add_micro: int, *, daily_cap_micro: int = 0,
    fold_limit: int = FOLD_BATCH, fold_all: bool = False,
    counter_epoch: int | None = None, fresh_add_micro: int | None = None,
    counter_micro: int | None = None,
    current_team: Callable[[AsyncSession], Awaitable[TeamNow]] | None = None,
    grow_to_micro: int | None = None, balance_percent: int = 100,
    ceiling_micro: int | None = None,
) -> Allowance:
    """Fold a batch of queued charges, then move `add_micro` from the balance into the team's
    allowance hold, opening the hold if there is none. In the caller's transaction, before any
    other money write.

    The move is `reserve`'s conditional UPDATE and writes a `reserve` entry. A balance that
    cannot cover it adds nothing and raises nothing: the fold still stands, and `added_micro`
    of 0 tells the caller to stop spending from the allowance. `add_micro` is money, not a
    provider cost: no margin is applied. Writes on the hold (`heartbeat_at`) the instant until
    which calls may be admitted against it: now plus `money_allowance_fresh_s`. A refill
    that leaves the hold's counter with nothing to offer leaves that instant where it was: it
    added nothing, and the counter is gone or shows nothing (`counter_micro`, what it shows).

    `add_micro` is what the caller's counter is short of, and a counter speaks only for the
    hold it was built for. With `fresh_add_micro`, a hold whose epoch is not `counter_epoch` (a
    new one, or one the counter was never built for) gets that amount instead: what the counter
    shows is dropped when the new hold's counter replaces it, and must not count as there.

    `fold_all` folds the whole queue instead of one batch. A caller that must know the balance
    with every queued charge applied (it is about to let calls spend again after an overrun)
    passes it: `overdrawn` is only as good as the charges that were folded before it was read.

    With `daily_cap_micro`, nothing is added that could take the day past the cap. The day's
    worst case (`committed_today`) is read AFTER the fold, under the hold's lock, and the amount
    asked for is added to it. `over_cap` reports that it exceeds the cap before adding anything.
    `daily_cap_micro` is the cap its caller saw, which can be some time ago for a refill that
    waited its turn. `current_team` reads the team's cap at that same point, in this
    transaction, and the stricter of the two applies: a cap the team has just lowered holds.

    `grow_to_micro` asks for more: the counter brought up to that figure (`paced_target`), as
    far as the team's money allows, where `add` is all that is asked for otherwise. Only the
    part beyond `add` is limited, so a refill never adds less than it would without it. The
    limits are on the hold after the refill, read under its lock: it carries what the counter
    shows, what calls in flight took, and what a counter lost with the store left behind, which
    no call can reach. It holds at most `balance_percent` of the balance `current_team` read,
    at most `ceiling_micro`, and at most `balance_percent` of what the daily cap has left, so
    calls on the exact path, whose cap check counts all of the hold as spent, keep the rest. A
    balance the queue's claims leave short of the growth gives that part back first. It needs
    `current_team`, whose read of the row is where the balance comes from.
    """
    if grow_to_micro is not None and current_team is None:
        raise ValueError("a refill sized to the team's spend reads the balance with current_team")
    mark_money(db, "refill", org_id=org_id)
    add = max(0, int(add_micro))
    if fold_all:
        await _wait_for_folds(db, org_id)
    hold = await _lock_allowance(db, org_id, keeps=True)
    if hold is not None and counter_epoch is not None and counter_epoch > _epoch(hold):
        # The store's counter names a later epoch than the hold: the hold's counter was retired
        # (by a deletion of the team that did not commit) and nothing can be published for it
        # again. Nothing is added: money put there would be out of every call's reach. Nothing
        # is returned either, and the hold's deadline is left alone: calls admitted before the
        # retiring still stand on this money, and the idle sweep returns it once the longest of
        # them can have ended. The next refill after that opens a hold the store will take.
        folded = (await _apply_charges(db, org_id, hold, await _claim_all_charges(db, org_id))
                  if fold_all else await _fold(db, org_id, hold, fold_limit))
        return Allowance(_epoch(hold), hold.amount_micro, 0, folded,
                         admit_until=hold.heartbeat_at, retired=True)
    rebuilding = fresh_add_micro is not None and (hold is None or _epoch(hold) != counter_epoch)
    if rebuilding:
        add = max(0, int(fresh_add_micro))
    # What the counter shows that will still be there after this refill: nothing, when its add
    # replaces the counter.
    shown = 0 if rebuilding else max(0, int(counter_micro or 0))
    grow = 0 if grow_to_micro is None else max(0, int(grow_to_micro) - shown - add)
    opened = False
    if hold is None and add:
        # Two callers can both find no row. The insert decides which one opens it, and the
        # other waits on the lock below and tops up the row the first one made.
        insert = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
        now = _now()
        opened = (await db.execute(insert(Hold).values(
            id=allowance_id(org_id), org_id=org_id, endpoint_id="", amount_micro=0,
            created_at=now, purchased_only=False, allowance=True, heartbeat_at=now,
        ).on_conflict_do_nothing(index_elements=[Hold.id]))).rowcount == 1
        hold = await _lock_allowance(db, org_id, keeps=True)
    folded = (await _apply_charges(db, org_id, hold, await _claim_all_charges(db, org_id))
              if fold_all else await _fold(db, org_id, hold, fold_limit))
    over_cap = False
    held = hold.amount_micro if hold is not None else 0
    if current_team is not None:
        team = await current_team(db)
        daily_cap_micro = min(
            (cap for cap in (daily_cap_micro, team.daily_cap_micro) if cap > 0), default=0)
        grow = min(grow, max(0, team.balance_micro * balance_percent // 100 - held - add))
    if ceiling_micro is not None:
        grow = min(grow, max(0, ceiling_micro - held - add))
    if daily_cap_micro > 0:
        exposed = await committed_today(db, org_id)
        over_cap = exposed > daily_cap_micro
        if exposed + add > daily_cap_micro:
            add = grow = 0
        grow = min(grow, max(
            0, (daily_cap_micro - exposed) * balance_percent // 100 - held - add))
    add += grow
    debited, counted = False, {}
    if hold is not None and add:
        counted = _spent_today_values(add) if hold.created_at >= _day_start() else {}
        with money_stage(db, "reserve_balance"):
            debited = (await db.execute(
                update(Org).where(Org.id == org_id, Org.balance_micro >= add)
                .values(balance_micro=Org.balance_micro - add, **counted))).rowcount == 1
    # What the balance has free of the queue's claims, read after the debit as `reserve` does:
    # the debit holds the team's row, so the two belong to one moment. A charge queued for more
    # than its call set aside is owed by the balance from the moment it is queued, folded or not.
    with money_stage(db, "reserve_queue"):
        free = int((await db.execute(
            select(Org.balance_micro - _queued_unbacked(org_id)).where(Org.id == org_id)
        )).scalar() or 0)
    if debited and free < 0:
        # Undo the debit as it was made: the growth alone when that leaves the rest covered,
        # all of it otherwise. The day's counter is taken back from the day the debit counted
        # it on, whatever the clock says now: a midnight between the two must not open the new
        # day below zero.
        back = grow if 0 < grow and free + grow >= 0 else add
        uncounted = {"spent_today_micro": Org.spent_today_micro - back} if counted else {}
        with money_stage(db, "update_balance"):
            await db.execute(update(Org).where(Org.id == org_id).values(
                balance_micro=Org.balance_micro + back, **uncounted))
        free, add = free + back, add - back
        debited = add > 0
    overdrawn = free < 0
    if hold is None:
        return Allowance(None, 0, 0, folded, over_cap, overdrawn)
    added = 0
    if debited:
        added = add
        hold.amount_micro += add
        await _entry(db, org_id=org_id, kind="reserve", amount_micro=-add, call_id=hold.id,
                     meta={"allowance": True, "charged_micro": add,
                           "hold_micro": hold.amount_micro})
    if opened and not added:
        await db.delete(hold)
        return Allowance(None, 0, 0, folded, over_cap, overdrawn)
    if not added and (rebuilding or counter_micro == 0):
        return Allowance(_epoch(hold), hold.amount_micro, 0, folded, over_cap, overdrawn,
                         hold.heartbeat_at)
    # Never earlier than one already published: the store keeps the latest too, and a sweep
    # must be able to trust this row whatever freshness the process that wrote it was running.
    admit_until = _now() + timedelta(seconds=get_settings().money_allowance_fresh_s)
    hold.heartbeat_at = max(hold.heartbeat_at or admit_until, admit_until)
    return Allowance(_epoch(hold), hold.amount_micro, added, folded, over_cap, overdrawn,
                     hold.heartbeat_at)


class Closed(NamedTuple):
    """`released_micro` went back to the balance; `remaining_micro` is still in the hold (0 once
    the hold is gone). `epoch` names the hold that was closed, None when there was none."""

    released_micro: int
    remaining_micro: int
    folded: Folded
    epoch: int | None = None


async def close_allowance_in_transaction(
    db: AsyncSession, org_id: int, *, reason: str, release_micro: int | None = None,
    epoch: int | None = None,
) -> Closed:
    """Fold every queued charge, then return allowance money to the balance with a `release`
    entry. In the caller's transaction, before any other money write.

    With `epoch`, money is returned only from the hold of that epoch: a caller that took a
    figure out of one hold's counter must not return it from a hold opened since, which stands
    behind other calls. Checked under the hold's lock; on another hold, or none, nothing is
    returned and the queue is still folded.

    `release_micro=None` returns all of it and deletes the hold. Charges recorded after that find
    no hold and come straight out of the balance, so use it only once no call can still be
    spending from the allowance. A number returns at most that much and keeps the hold: the
    way to stop new spending while calls already admitted finish against what is left.
    """
    mark_money(db, "close_allowance", org_id=org_id)
    if release_micro is None:
        await _guard_hold(db, org_id)
    await _wait_for_folds(db, org_id)
    hold = await _lock_allowance(db, org_id)
    if epoch is not None and hold is not None and _epoch(hold) != epoch:
        release_micro = 0
    return await _close(db, org_id, hold, reason, release_micro)


async def close_stale_allowance_in_transaction(
    db: AsyncSession, org_id: int, *, stale_before: datetime, reason: str,
) -> Closed | None:
    """Close a team's allowance in full if it stopped admitting calls before `stale_before`;
    None, and nothing touched, when there is no hold or it admitted calls later than that. The
    check is made under the hold's lock, so a refill that lands first keeps the hold. The
    caller picks `stale_before` at least one call's lifetime back, so no call admitted against
    the allowance can still be running.
    """
    mark_money(db, "close_allowance", org_id=org_id)
    await _guard_hold(db, org_id)
    await _wait_for_folds(db, org_id)
    hold = await _lock_allowance(db, org_id)
    if hold is None or (hold.heartbeat_at or hold.created_at) >= stale_before:
        return None
    return await _close(db, org_id, hold, reason, None)


Shard = tuple[int, int]
"""`(index, count)`: the teams whose number leaves `index` when divided by `count`."""


def _in_shard(column, shard: Shard | None):
    if shard is None or shard[1] <= 1:
        return true()
    return column % shard[1] == shard[0]


async def stale_allowance_orgs(db: AsyncSession, stale_before: datetime, *,
                               after: int = 0, limit: int = 50,
                               shard: Shard | None = None) -> list[int]:
    """Teams whose allowance hold stopped admitting calls before `stale_before`, in the order of
    their numbers, a page at a time: `after` is the last team of the page before. A read; the
    close re-checks under the lock."""
    return list((await db.execute(
        select(Hold.org_id).where(
            Hold.allowance.is_(True), Hold.org_id > after, _in_shard(Hold.org_id, shard),
            func.coalesce(Hold.heartbeat_at, Hold.created_at) < stale_before)
        .order_by(Hold.org_id).limit(limit))).scalars())


_QUEUED_TEAMS = """
WITH RECURSIVE teams(org_id) AS (
    SELECT (SELECT min(org_id) FROM callcharge)
    UNION ALL
    SELECT (SELECT min(c.org_id) FROM callcharge c WHERE c.org_id > teams.org_id)
    FROM teams WHERE teams.org_id IS NOT NULL
)
SELECT org_id, oldest FROM (
    SELECT t.org_id,
           (SELECT min(c.created_at) FROM callcharge c
            WHERE c.org_id = t.org_id AND c.created_at < :queued_before) AS oldest
    FROM teams t
    WHERE t.org_id IS NOT NULL AND t.org_id % :shard_count = :shard_index
) queued
WHERE oldest IS NOT NULL{after}
ORDER BY oldest, org_id
LIMIT :limit
"""
_FIRST_PAGE = text(_QUEUED_TEAMS.format(after=""))
_NEXT_PAGE = text(_QUEUED_TEAMS.format(
    after=" AND (oldest > :after_oldest OR (oldest = :after_oldest AND org_id > :after_org))"))

QueuedTeam = tuple[int, Any]
"""`(org_id, oldest)`: a team and when its oldest queued charge was written, as read."""


async def queued_teams(db: AsyncSession, queued_before: datetime, *, limit: int = 500,
                       shard: Shard | None = None,
                       after: QueuedTeam | None = None) -> list[QueuedTeam]:
    """Teams with a charge queued before `queued_before`, the team whose oldest charge has waited
    longest first, at most `limit` of them, starting after `after` (the last of the page before).

    The queue is walked one team number at a time on `ix_callcharge_org_id_created_at` (each
    step the next number, one index probe), and a team's oldest charge is one more probe, taken
    only for the teams of `shard`. So a share costs a probe per team with a queue plus one per
    team of its own, however many rows those teams have queued; a share with no queue of its own
    reads no queued row at all. The walk itself grows with the number of teams that have a
    queue, in every share: with very many of them, more shares make each share's list shorter,
    not its walk."""
    index, count = shard if shard is not None and shard[1] > 1 else (0, 1)
    params = {"queued_before": queued_before, "shard_count": count, "shard_index": index,
              "limit": limit}
    if after is not None:
        params.update(after_org=after[0], after_oldest=after[1])
    rows = await db.execute(_FIRST_PAGE if after is None else _NEXT_PAGE, params)
    return [(row[0], row[1]) for row in rows]


async def _close(db: AsyncSession, org_id: int, hold: Hold | None, reason: str,
                 release_micro: int | None) -> Closed:
    folded = await _apply_charges(db, org_id, hold, await _claim_all_charges(db, org_id))
    if hold is None:
        return Closed(0, 0, folded)
    released = hold.amount_micro if release_micro is None else min(
        max(0, int(release_micro)), hold.amount_micro)
    if released:
        hold.amount_micro -= released
        counted = -released if hold.created_at >= _day_start() else 0
        await _add_balance(db, org_id, released, spent_delta_micro=counted)
        await _entry(db, org_id=org_id, kind="release", amount_micro=released, call_id=hold.id,
                     meta={"allowance": True, "reason": reason, "hold_micro": hold.amount_micro})
    remaining = hold.amount_micro
    if release_micro is None:
        await db.delete(hold)
    return Closed(released, remaining, folded, _epoch(hold))
