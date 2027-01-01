"""The ONE code path that moves money. Nothing else may write creditblock/ledgerentry/hold or
`org.balance_micro` - every mutation goes through the six operations below.

Units: **integer micro-USD** (1e-6 USD) everywhere. Never floats, never cents. A catalog call costs
~600 micro ($0.0006), so cents cannot represent one call and floats cannot be summed for a year
without drifting. The only float in sight is the margin RATE, and it is turned into an integer
immediately (see `with_margin`).

Shape:
  grant   → new promotional block, balance up            (org creation)
  topup   → new purchased block, balance up              (phase 4: after Stripe has authorized)
  reserve → balance down by the estimate, Hold opened    (the hot-path spend gate)
  settle  → blocks down by the observed cost, Hold closed, balance refunded the difference
  release → Hold closed, balance refunded in full        (upstream failure — not billable)
  revoke  → a refunded payment's blocks down, balance down by the same, never below zero

Invariant: `org.balance_micro == sum(block.remaining_micro) - sum(open hold.amount_micro)`.
It is a materialized column, not a query, because `reserve` has to be a single conditional UPDATE
(see below) — and every operation writes its LedgerEntry in the SAME transaction as the movement,
synchronously, in-request. Never route a ledger write through `audit.py`: it drops rows past its
queue bound and swallows exceptions, which is right for analytics and fatal for money.

**Margin is applied INSIDE this module** (`with_margin`), at reserve AND at settle — callers pass raw
provider cost in micro-USD and never think about markup. Doing it here is what makes the rate
auditable: every reserve/settle entry records the `margin` that was in force, so a rate change can't
retroactively rewrite what a call cost. (The alternative — margin at the call site — would let two
call sites disagree.)

Concurrency: `reserve` is one statement —
    UPDATE org SET balance_micro = balance_micro - :est WHERE id = :org AND balance_micro >= :est
so the database, not our process, decides who gets the last cent. rowcount 0 means insufficient
funds. This is why there is no SELECT-then-UPDATE and no application lock, and it behaves the same
on SQLite and Postgres. N concurrent callers against a balance that affords K get exactly K
successes.

Hold reaper: LAZY, at the top of `reserve`, scoped to the org that is calling. A crash between
relay and settle would otherwise strand that money forever, and the alternative (a background timer)
would need a scheduler, a leader election on multi-instance deploys, and would still only run on a
timer. Sweeping one org's stale holds is a single indexed DELETE-ish pass on the rare occasion any
exist, paid by the caller who benefits from it — and any org that never calls again has no balance
to strand in the first place.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from typing import NamedTuple

from sqlalchemy import case, delete, func, literal_column, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...config import get_settings
from ...ids import new_id
from ...infra import empty_balance
from ...infra.day_counter import newer_day
from ...infra.money_trace import mark_money, money_stage
from ...models import (
    AsyncTaskRecord,
    CallCharge,
    CreditBlock,
    Hold,
    LedgerEntry,
    MemberSpend,
    Org,
    PromoCampaign,
    TagSpend,
    TagSpendDay,
)
from . import tag_rollup
from .one_statement import AlsoWrite as AlsoWrite, close_hold_alone as close_hold_alone

# Block consumption order: promotional credit burns first, then the oldest purchased block. Promo is
# a marketing expense and never refundable, so spending it first keeps the refundable (and disputable)
# purchased pool as small as possible for as long as possible.
#
# `referral` sits alongside `promotional` at 0 for exactly that reason — a referral bonus is marketing
# spend we can never be asked to return, so it must burn before the money someone actually paid us.
# It is a separate kind ONLY so reporting can tell the two apart. Note that an unrecognised kind
# sorts LAST (`.get(kind, 99)` in `_consume_blocks`), i.e. after purchased: any new non-refundable
# kind must be added here or it silently gets the most expensive treatment available.
# `bonus` (the tiered extra on a manual top-up, `billing.bonus_for_topup`) is the same kind of thing:
# marketing spend keyed to a payment, never refundable, so it burns first too.
# `earned`: a hub seller's credit - spent after the free kinds and
# before purchased money, so a maker's own dollars are used last.
_KIND_ORDER = {"promotional": 0, "referral": 0, "bonus": 0, "campaign": 1, "earned": 2, "purchased": 3}


class InsufficientBalance(Exception):
    """`reserve` lost the race for the last cent (or never had it). Carries the numbers a 402 needs."""

    def __init__(self, org_id: int, balance_micro: int, required_micro: int) -> None:
        self.org_id = org_id
        self.balance_micro = balance_micro
        self.required_micro = required_micro
        super().__init__(
            f"org {org_id}: balance {balance_micro} micro-USD is short of the {required_micro} "
            f"micro-USD this call reserves"
        )


class PurchasedCreditShort(InsufficientBalance):
    """A `purchased_only` reserve: the purchased blocks, less this org's open purchased-only holds,
    cannot cover it. `balance_micro` is the whole balance; `purchased_micro` what purchased-only
    calls can still draw."""

    def __init__(self, org_id: int, balance_micro: int, purchased_micro: int,
                 required_micro: int) -> None:
        super().__init__(org_id, balance_micro, required_micro)
        self.purchased_micro = purchased_micro


def _now() -> datetime:
    # Naive UTC — same convention as models._now (TIMESTAMP WITHOUT TIME ZONE; asyncpg rejects
    # tz-aware values into those columns).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _id() -> str:
    return new_id()


@lru_cache(maxsize=16)
def margin_ratio(margin: float) -> tuple[int, int]:
    """The multiplier `1 + margin` as an exact integer fraction `(numerator, denominator)`.

    The rate is read as the decimal it is configured as (0.1 is one tenth), not as the binary
    float nearest to it, so every amount is computed in integers."""
    rate = Fraction(str(margin))
    return rate.numerator + rate.denominator, rate.denominator


def with_margin(cost_micro: int) -> int:
    """Provider cost → what the org is charged, in micro-USD. Rounds UP on any remainder:
    never charge less than the call cost us, and a sub-micro remainder is not representable."""
    margin = get_settings().platform_margin
    if margin <= 0:
        return int(cost_micro)
    numerator, denominator = margin_ratio(margin)
    return -(-int(cost_micro) * numerator // denominator)


def usd(amount_micro: int) -> float:
    """micro-USD → USD, for DISPLAY only. Never feed this back into a balance computation."""
    return round(amount_micro / 1_000_000, 6)


async def _entry(
    db: AsyncSession, *, org_id: int, kind: str, amount_micro: int,
    block_id: str | None = None, call_id: str | None = None,
    endpoint_id: str | None = None, meta: dict | None = None,
    created_at: datetime | None = None,
) -> LedgerEntry:
    # `created_at` is passed in when another row must carry the SAME instant (settle stamps its tag
    # rows with it). Two `_now()` calls a microsecond apart can straddle a reporting boundary, and
    # then one query counts the call and the other doesn't.
    row = LedgerEntry(
        id=_id(), org_id=org_id, kind=kind, amount_micro=amount_micro, block_id=block_id,
        call_id=call_id, endpoint_id=endpoint_id, meta=meta or {},
        **({"created_at": created_at} if created_at is not None else {}),
    )
    db.add(row)
    return row


def _day_start(at: datetime | None = None) -> datetime:
    return (at or _now()).replace(hour=0, minute=0, second=0, microsecond=0)


def _spent_today_values(delta_micro: int, at: datetime) -> dict:
    """SET clause that folds a movement made at `at` into the org's daily-spend counter.

    The counter is "committed since midnight UTC": settled today plus still held from today. The
    first movement of a new UTC day resets it to that movement instead of adding to yesterday's
    total. Always applied inside the statement that already holds the org row (the balance
    UPDATE), so it costs no extra lock and cannot disagree with the balance about which
    transaction it belongs to.

    The day does not move backwards at midnight. A statement can wait for the row behind one that commits after
    midnight, and then finds a newer day than its own: its amount belongs to the day that ended,
    whose total nothing reads any more, so the new day's counter stays as it is. A day the
    database has not reached is replaced instead (`newer_day`). `at` must be the
    instant the movement is recorded with (the settle entry, the hold it opens), so the journal
    puts it on the same day.
    """
    day = at.date()
    newer = newer_day(Org.spent_today_day, day)
    return {
        "spent_today_micro": case(
            (Org.spent_today_day == day, Org.spent_today_micro + delta_micro),
            (newer, Org.spent_today_micro), else_=delta_micro),
        "spent_today_day": case((newer, Org.spent_today_day), else_=day),
    }


async def _add_balance(db: AsyncSession, org_id: int, delta_micro: int, *,
                       spent_delta_micro: int = 0, at: datetime | None = None) -> None:
    """Unconditional balance move (grants, refunds). The CONDITIONAL one lives in `reserve`.

    `spent_delta_micro` rides in the same UPDATE: settle and release move the balance AND change
    what counts as committed today, and the two must land in one statement. `at` is the instant
    of that movement, the one its caller compared the hold's day with.
    """
    values: dict = {"balance_micro": Org.balance_micro + delta_micro}
    if spent_delta_micro:
        values.update(_spent_today_values(spent_delta_micro, at or _now()))
    mark_money(db, org_id=org_id)
    if delta_micro > 0:
        empty_balance.credited(db, org_id)
    with money_stage(db, "update_balance"):
        await db.execute(update(Org).where(Org.id == org_id).values(**values))


async def grant(
    db: AsyncSession, org_id: int, *, amount_micro: int | None = None,
    kind: str = "promotional", meta: dict | None = None, once: bool = True,
    campaign_id: int | None = None,
) -> CreditBlock | None:
    """Credit an org with a non-purchased block (the signup promo). Stages in the caller-owned
    transaction - the caller commits.

    `once=True` (the default) makes it idempotent per (org, kind): an org that already holds a block
    of this kind gets nothing and `None` comes back. That is what lets the org-creation hook be safe
    to call from more than one door, and what keeps a retry from double-granting. The `once` check
    remains a check-then-act with no backing unique index, so it is NOT safe under concurrency:
    callers racing for money owed to a third party pass `once=False` and bring their own unique row
    to arbitrate (see `Referral`).
    """
    mark_money(db, "grant", org_id=org_id)
    amount = get_settings().promo_grant_micro if amount_micro is None else int(amount_micro)
    if amount <= 0:
        return None
    if once:
        with money_stage(db, "grant_lookup"):
            existing = (await db.execute(
                select(CreditBlock.id).where(CreditBlock.org_id == org_id, CreditBlock.kind == kind)
            )).first()
        if existing is not None:
            return None
    block = CreditBlock(id=_id(), org_id=org_id, kind=kind, amount_micro=amount, remaining_micro=amount,
                        campaign_id=campaign_id)
    db.add(block)
    await _add_balance(db, org_id, amount)
    await _entry(db, org_id=org_id, kind="grant", amount_micro=amount, block_id=block.id,
                 meta={**(meta or {}), "block_kind": kind})
    return block


async def topup(
    db: AsyncSession, org_id: int, amount_micro: int, payment_ref: str, *, meta: dict | None = None,
) -> CreditBlock:
    """Credit PURCHASED balance for an already-authorized payment. Stages in the caller-owned
    transaction - the caller must commit PROMPTLY: a concurrent redelivery of the same
    `payment_ref` blocks at its flush until this transaction commits.

    `payment_ref` (a Stripe PaymentIntent id in phase 4) is the idempotency key: webhooks redeliver,
    so a second call with the same ref returns the existing block and moves no money. This module
    knows nothing about Stripe — the caller is responsible for having verified the payment first.
    """
    mark_money(db, "topup", org_id=org_id)
    if amount_micro <= 0:
        raise ValueError("topup amount must be positive")
    if not payment_ref:
        raise ValueError("topup requires a payment reference (the idempotency key)")
    existing = await _block_for_payment(db, payment_ref)
    if existing is not None:
        return existing  # already credited — a redelivered webhook, not a second purchase
    block = CreditBlock(id=_id(), org_id=org_id, kind="purchased", amount_micro=int(amount_micro),
                        remaining_micro=int(amount_micro), stripe_payment_intent=payment_ref)
    # A SAVEPOINT, not a session rollback: this runs inside the CALLER's transaction now, and a
    # plain db.rollback() on the lost race would destroy their other staged work. The savepoint is
    # HELD OPEN rather than released here, for the same SQLite reason as adsconv.queue: the driver
    # defers BEGIN, so a savepoint opened as the transaction's first statement IS the transaction,
    # and releasing it would COMMIT the block before the balance moves. Held open, block, balance
    # and entry land or vanish together with the caller's commit or rollback, on both backends.
    # The UNIQUE index on stripe_payment_intent still fires at the flush, BEFORE any balance moves.
    with money_stage(db, "topup_savepoint"):
        nested = await db.begin_nested()
    try:
        db.add(block)
        with money_stage(db, "topup_flush"):
            await db.flush()
    except IntegrityError:
        # Lost to a concurrent delivery. The flush blocked on the winner's row until the winner's
        # transaction committed, so this re-SELECT (a fresh statement) sees the winner's block:
        # same answer as the sequential path, no 500, and the caller's pending writes survive.
        await nested.rollback()
        winner = await _block_for_payment(db, payment_ref)
        if winner is None:  # the constraint fired, so a row exists
            raise
        return winner
    await _add_balance(db, org_id, int(amount_micro))
    await _entry(db, org_id=org_id, kind="topup", amount_micro=int(amount_micro), block_id=block.id,
                 meta={**(meta or {}), "payment_ref": payment_ref})
    return block


async def _block_for_payment(db: AsyncSession, payment_ref: str) -> CreditBlock | None:
    with money_stage(db, "topup_lookup"):
        return (await db.execute(
            select(CreditBlock).where(CreditBlock.stripe_payment_intent == payment_ref)
        )).scalars().first()


class RevokeTarget(NamedTuple):
    """How much of one block a refund has withdrawn in total so far: cumulative, never a delta."""

    block_id: str
    target_micro: int


class Revoked(NamedTuple):
    block_id: str
    revoked_micro: int    # taken by this call
    shortfall_micro: int  # still owed to the target after it, spent or held
    held_micro: int       # the part of the shortfall still on the block, held by calls in flight
    refund_rose: bool     # the target is above every earlier one: a refund not seen before
    recorded: bool        # this call wrote an entry


async def block_for_payment(db: AsyncSession, payment_ref: str) -> CreditBlock | None:
    """The purchased block a payment funded, keyed as `topup` keys it."""
    return await _block_for_payment(db, payment_ref)


async def revoke_in_transaction(
    db: AsyncSession, org_id: int, targets: Sequence[RevokeTarget], *, meta: dict | None = None,
) -> list[Revoked]:
    """Withdraw unspent credit from the named blocks of a payment that was refunded. Stages only.

    Each target is cumulative: what has been revoked from that block is read from its own `revoke`
    entries under the block lock, so a redelivered or out-of-order refund event takes nothing twice.
    A take is bounded by the block's remaining credit and by the org's unheld balance, so neither
    ever goes negative; what cannot be taken is reported as a shortfall, and `held_micro` says how
    much of it a later run can still take once calls in flight let go of it.
    """
    mark_money(db, "revoke", org_id=org_id)
    wanted = {t.block_id: max(0, int(t.target_micro)) for t in targets}
    if not wanted:
        return []
    with money_stage(db, "lock_blocks"):
        blocks = {b.id: b for b in (await db.execute(
            select(CreditBlock).where(CreditBlock.org_id == org_id, CreditBlock.id.in_(wanted))
            .order_by(CreditBlock.org_id, CreditBlock.id).with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().all()}
    # Org after the blocks: the order settlement takes them in.
    with money_stage(db, "lock_balance"):
        balance = int((await db.execute(
            select(Org.balance_micro).where(Org.id == org_id).with_for_update(key_share=True)
        )).scalar() or 0)
    with money_stage(db, "revoke_history"):
        history = (await db.execute(
            select(LedgerEntry.block_id, LedgerEntry.amount_micro, LedgerEntry.meta)
            .where(LedgerEntry.kind == "revoke", LedgerEntry.block_id.in_(list(blocks)))
        )).all()
    taken: dict[str, int] = {}
    last_target: dict[str, int] = {}
    for block_id, amount, entry_meta in history:
        taken[block_id] = taken.get(block_id, 0) - int(amount)
        target = int((entry_meta or {}).get("target_micro") or 0)
        last_target[block_id] = max(last_target.get(block_id, 0), target)
    out: list[Revoked] = []
    total = 0
    for block_id, target in wanted.items():
        block = blocks.get(block_id)
        if block is None:
            continue
        target = min(target, int(block.amount_micro))
        owed = max(0, target - taken.get(block_id, 0))
        on_block = min(owed, int(block.remaining_micro))
        take = min(on_block, max(0, balance - total))
        rose = target > last_target.get(block_id, 0)
        recorded = take > 0 or rose
        if recorded:
            block.remaining_micro -= take
            db.add(block)
            total += take
            await _entry(db, org_id=org_id, kind="revoke", amount_micro=-take, block_id=block_id,
                         meta={**(meta or {}), "block_kind": block.kind, "target_micro": target,
                               "shortfall_micro": owed - take})
        if recorded or owed:
            out.append(Revoked(block_id, take, owed - take, on_block - take, rose, recorded))
    if total:
        with money_stage(db, "revoke_balance"):
            await db.execute(update(Org).where(Org.id == org_id)
                             .values(balance_micro=Org.balance_micro - total))
    return out


async def reserve(
    db: AsyncSession, org_id: int, endpoint_id: str, est_micro: int, *, meta: dict | None = None,
    tags: dict[str, str] | None = None, call_id: str | None = None, purchased_only: bool = False,
    member_id: int | None = None,
) -> str:
    """Withhold the estimated cost of one call and return its `call_id`. Commits.

    `est_micro` is the RAW provider estimate; the margin is applied here (see module docstring), so
    the amount actually withheld is `with_margin(est_micro)`. Raises `InsufficientBalance` when the
    balance can't cover it — the caller turns that into a 402.

    `tags` is the caller's `X-Treg-Meta` bag. An EXPLICIT parameter, never read out of `meta`: what a
    call is attributed to decides who a builder bills, so it may not arrive through the same
    free-form channel that carries provenance. `settle`/`release` take it back off the stored rows
    rather than from their own caller — whoever reserved is whoever pays, so a header changing
    mid-flight cannot reattribute a charge that is already in progress.

    Reaps this org's stale holds first, so a call that crashed before settling can't keep money out
    of circulation (and can't make a funded org look broke).
    """
    try:
        call_id = await reserve_in_transaction(
            db, org_id, endpoint_id, est_micro, meta=meta, tags=tags, call_id=call_id,
            purchased_only=purchased_only, member_id=member_id)
    except InsufficientBalance:
        await db.rollback()
        raise
    await db.commit()
    return call_id


async def reserve_in_transaction(
    db: AsyncSession, org_id: int, endpoint_id: str, est_micro: int, *, meta: dict | None = None,
    tags: dict[str, str] | None = None, call_id: str | None = None, purchased_only: bool = False,
    member_id: int | None = None,
) -> str:
    """Stage one call reservation in the caller-owned transaction.

    Lazy stale-hold releases still commit independently before the balance gate. The caller must
    commit a successful reservation or roll back an insufficient one.

    `purchased_only` adds a second gate before the balance one: the org's purchased blocks, less
    its open purchased-only holds, must cover the charge, and the hold settles from purchased
    blocks alone (`PurchasedCreditShort` otherwise, a subclass of `InsufficientBalance`).

    `member_id` attributes the hold to a member whose daily spend limit applies (`MemberSpend`).
    """
    mark_money(db, "reserve", org_id=org_id, call_id=call_id)
    with money_stage(db, "reap_stale_holds"):
        await reap_stale_holds(db, org_id=org_id)
    charged = max(0, with_margin(int(est_micro)))
    # The caller may supply the id so ONE value identifies the call everywhere: the hold, both
    # ledger entries, the audit row and the X-Treg-Call-Id the caller gets back.
    call_id = call_id or _id()
    mark_money(db, "reserve", org_id=org_id, call_id=call_id)
    if purchased_only and charged > 0:
        await _purchased_gate(db, org_id, charged)
    reserved_at = _now()  # the counter's day and the hold's: settle and release compare them
    with money_stage(db, "reserve_balance"):
        result = await db.execute(
            # The gate. One statement: the WHERE is the check and the SET is the debit, so two concurrent
            # callers cannot both pass it. rowcount 0 = the balance was not there.
            update(Org)
            .where(Org.id == org_id, Org.balance_micro >= charged)
            .values(balance_micro=Org.balance_micro - charged, **_spent_today_values(charged, reserved_at))
        )
    if result.rowcount != 1:
        # The same figure the refusal below reports: what is free of the queue's claims.
        with money_stage(db, "read_balance"):
            balance = (await db.execute(
                select(Org.balance_micro - _queued_unbacked(org_id)).where(Org.id == org_id)
            )).scalar() or 0
        raise InsufficientBalance(org_id, int(balance), charged)
    # The debit holds the team's row, so the balance cannot move again before this transaction
    # ends, and the queue is read after it: both belong to one moment. Read before the debit,
    # or in the debit's own statement (PostgreSQL rechecks a row it waited for against the
    # snapshot the statement began with), the queue could be older than the balance.
    with money_stage(db, "reserve_queue"):
        queued = (await db.execute(
            select(CallCharge.call_id).where(CallCharge.org_id == org_id).limit(1))).first()
    if queued is not None:
        with money_stage(db, "reserve_queue"):
            left = int((await db.execute(
                select(Org.balance_micro - _queued_unbacked(org_id)).where(Org.id == org_id)
            )).scalar() or 0)
        if left < 0:
            await _add_balance(db, org_id, charged, spent_delta_micro=-charged, at=reserved_at)
            raise InsufficientBalance(org_id, left + charged, charged)
    db.add(Hold(id=call_id, org_id=org_id, endpoint_id=endpoint_id or "", amount_micro=charged,
                purchased_only=purchased_only, created_at=reserved_at))
    await _entry(db, org_id=org_id, kind="reserve", amount_micro=-charged, call_id=call_id,
                 endpoint_id=endpoint_id,
                 meta={**(meta or {}),
                       "estimated_micro": int(est_micro), "charged_micro": charged,
                       "purchased_only": purchased_only,
                       "margin": get_settings().platform_margin, "tags": dict(tags or {})})
    # One row per caller tag, at the estimate, in THIS transaction. A builder's budget and invoice are
    # read from these; writing them anywhere else (or later) would make both lossy.
    for dim, val in (tags or {}).items():
        db.add(TagSpend(org_id=org_id, dim=dim, val=val, hold_id=call_id, amount_micro=charged))
    if member_id is not None:
        db.add(MemberSpend(org_id=org_id, membership_id=member_id, hold_id=call_id,
                           amount_micro=charged))
    return call_id


def _charge_parts(org_id: int):
    """Two per-row SQL expressions over `CallCharge`: what a queued charge may take from the
    team's allowance hold, and what it takes from the balance outright.

    The hold pays only what a call set aside, and only for a call it admitted
    (`hold_created_at` names the hold; a row without one is paid from whichever hold there is).
    The rest is owed by the balance: the call's overrun, and all of a charge whose hold has
    been closed since, with or without another opened in its place.
    """
    own = or_(CallCharge.hold_created_at.is_(None),
              CallCharge.hold_created_at == select(Hold.created_at).where(
                  Hold.id == f"allowance:{org_id}").scalar_subquery())
    set_aside = CallCharge.amount_micro - CallCharge.overrun_micro
    return (case((own, set_aside), else_=0),
            CallCharge.overrun_micro + case((own, 0), else_=set_aside))


def _queued_unbacked(org_id: int):
    """What a team's queued call charges will take from its balance when they are applied: what
    they owe it outright, and what they may take from the allowance hold beyond what the hold
    has left (`_charge_parts`). The balance still shows this money, and it is already spent.
    A SQL expression: one pass over the team's queue, and the hold's amount is read only when
    something is queued."""
    from_hold, outright = _charge_parts(org_id)
    queued = (
        select(func.coalesce(func.sum(outright), 0).label("outright"),
               func.coalesce(func.sum(from_hold), 0).label("from_hold"))
        .where(CallCharge.org_id == org_id)
        .subquery())
    held = func.coalesce(
        select(Hold.amount_micro).where(Hold.id == f"allowance:{org_id}").scalar_subquery(), 0)
    beyond_hold = case((queued.c.from_hold > 0,
                        case((queued.c.from_hold > held, queued.c.from_hold - held), else_=0)),
                       else_=0)
    return select(queued.c.outright + beyond_hold).scalar_subquery()


def _pays_purchased_only():
    """The blocks a purchased-only charge may draw: purchased credit, and campaign credit whose
    campaign allows it right now (`PromoCampaign.video_allowed`, read live so switching it off also
    stops credit already granted)."""
    return or_(CreditBlock.kind == "purchased", (CreditBlock.kind == "campaign") & CreditBlock.campaign_id.in_(
        select(PromoCampaign.id).where(PromoCampaign.video_allowed.is_(True))))


async def _purchased_gate(db: AsyncSession, org_id: int, charged: int) -> None:
    # Locking the purchased blocks serializes purchased-only reserves of one org, in the same
    # primary-key order `_lock_blocks` uses, before the Org row (settle's order too).
    with money_stage(db, "purchased_gate"):
        purchased = sum((await db.execute(
            select(CreditBlock.remaining_micro).where(
                CreditBlock.org_id == org_id, _pays_purchased_only(),
                CreditBlock.remaining_micro > 0)
            .order_by(CreditBlock.id).with_for_update())).scalars().all())
        held = (await db.execute(select(func.coalesce(func.sum(Hold.amount_micro), 0)).where(
            Hold.org_id == org_id, Hold.purchased_only.is_(True)))).scalar_one()
    available = max(0, int(purchased) - int(held))
    if available < charged:
        balance = (await db.execute(select(Org.balance_micro).where(Org.id == org_id))).scalar() or 0
        raise PurchasedCreditShort(org_id, int(balance), available, charged)


class _ClaimedHold(NamedTuple):
    """A hold's fields, COPIED OUT before its row was deleted.

    Deliberately values and not the ORM object: the `delete()` that claims the row can expire the
    matching instance in the session, and touching an expired attribute afterwards is implicit async
    I/O (MissingGreenlet). Reading everything up front makes that impossible rather than merely
    unlikely.
    """

    amount_micro: int
    org_id: int
    endpoint_id: str
    created_at: datetime
    purchased_only: bool = False


async def _claim_hold(db: AsyncSession, call_id: str) -> _ClaimedHold | None:
    """Take exclusive ownership of one open hold, or return None if it is gone or already claimed.

    CLAIM the hold before any money moves: the DELETE is what decides which of settle/release gets
    to close it, and the row it returns is the only copy of the hold's fields the winner uses.
    Loading the row and testing it is a check-then-act, and two paths that both read before either
    writes will both proceed — settle consuming blocks while release refunds the same money, which
    breaks `balance == sum(blocks) - sum(open holds)` and (since tag rows live here too) deletes a
    customer's spend out of the invoice after it has already left the balance.
    Same idiom as `reserve`'s conditional UPDATE, for the same reason: where two paths read before
    either writes, the database has to be the one that says no.

    A team's allowance hold is never claimed here: it stands behind many calls, so closing it as
    one call's hold would return money those calls have already spent.
    """
    mark_money(db, call_id=call_id)
    with money_stage(db, "claim_hold"):
        row = (await db.execute(
            delete(Hold).where(Hold.id == call_id, Hold.allowance.is_(False))
            .returning(Hold.amount_micro, Hold.org_id, Hold.endpoint_id, Hold.created_at,
                       Hold.purchased_only)
        )).one_or_none()
    if row is None:
        # Gone or lost the claim: somebody else is closing this hold. Deliberately NO rollback — the
        # DELETE matched nothing, so there is nothing to discard, and rolling back would EXPIRE every
        # object in the session. `reap_stale_holds` shares one session across a loop of preloaded
        # Hold rows, so that expiry would make the next `hold.id` implicit async I/O
        # (MissingGreenlet) and kill the rest of the sweep.
        return None
    claimed = _ClaimedHold(row[0], row[1], row[2], row[3], bool(row[4]))
    mark_money(db, org_id=claimed.org_id, call_id=call_id)
    return claimed


async def settle(
    db: AsyncSession, call_id: str, actual_micro: int | None = None, *, meta: dict | None = None,
) -> int:
    """Close a hold against what the call ACTUALLY cost, and return the settled amount. Commits.

    `actual_micro` is the raw provider cost (margin applied here); `None` means "we never learned the
    real cost" and settles at the full reserved amount. Consumes blocks promotional-first then
    oldest-purchased-first, refunds `reserved - settled` to the balance, and deletes the hold.

    A no-op returning 0 when the hold is already gone — the reaper or a retry got there first, and a
    double settle must not charge twice.
    """
    consumed, claimed = await _settle_in_transaction(
        db, call_id, actual_micro, meta=meta)
    if claimed:
        await db.commit()
    return consumed


async def settle_in_transaction(
    db: AsyncSession, call_id: str, actual_micro: int | None = None, *, meta: dict | None = None,
) -> int:
    """Stage settlement in the caller-owned transaction and return the consumed amount."""
    consumed, _ = await _settle_in_transaction(db, call_id, actual_micro, meta=meta)
    return consumed


async def _settle_in_transaction(
    db: AsyncSession, call_id: str, actual_micro: int | None = None, *, meta: dict | None = None,
) -> tuple[int, bool]:
    mark_money(db, "settle", call_id=call_id)
    hold = await _claim_hold(db, call_id)
    if hold is None:
        return 0, False
    return await _settle_claimed(db, call_id, hold, actual_micro, meta=meta), True


async def _settle_claimed(
    db: AsyncSession, call_id: str, hold: _ClaimedHold, actual_micro: int | None,
    *, meta: dict | None = None, blocks: list[CreditBlock] | None = None,
) -> int:
    reserved = hold.amount_micro
    # ONE instant for this settlement — shared by the ledger entry and the tag rows below.
    settled_at = _now()
    settled = reserved if actual_micro is None else max(0, with_margin(int(actual_micro)))
    consumed, shortfall = await _consume_blocks(
        db, hold.org_id, settled, call_id, hold.endpoint_id, blocks=blocks,
        purchased_only=hold.purchased_only)
    # The hold came out of the balance at reserve time; give back whatever the call didn't use. If the
    # observed cost overran the estimate the delta is negative, which correctly takes MORE balance —
    # the next reserve is the gate that stops an overrun from compounding.
    # The daily counter: what settled today goes in; the hold it replaces comes out, but only if
    # that hold was counted today (a hold opened yesterday was yesterday's commitment).
    spent_delta = consumed - (reserved if hold.created_at >= _day_start(settled_at) else 0)
    if reserved != consumed or spent_delta:
        await _add_balance(db, hold.org_id, reserved - consumed, spent_delta_micro=spent_delta,
                           at=settled_at)
    await _entry(
        db, org_id=hold.org_id, kind="settle", amount_micro=-consumed, call_id=call_id,
        endpoint_id=hold.endpoint_id, created_at=settled_at,
        meta={**(meta or {}),
              "reserved_micro": reserved, "observed_micro": None if actual_micro is None else int(actual_micro),
              "settled_micro": settled, "consumed_micro": consumed,
              "refunded_micro": reserved - consumed, "margin": get_settings().platform_margin,
              # Blocks came up short of what the call cost (price drift, or a race with a refund):
              # the entry says so rather than the balance silently absorbing it. Written
              # UNCONDITIONALLY (0 when there was none) — as a conditional key a caller could
              # supply their own `block_shortfall_micro` and it would survive the merge on every
              # call that had no shortfall, which is most of them.
              "block_shortfall_micro": shortfall},
    )
    # The tag rows were written at the ESTIMATE; move them to what the call actually consumed and mark
    # them settled, which is what makes them invoiceable.
    # `created_at` is restamped to SETTLE time on purpose: `spend_since` windows on the settle
    # entry, so a hold opened before a window and settled inside it belongs to that window. Left
    # at reserve time, such a call showed up in the org total but not in any tag total.
    with money_stage(db, "update_tag_spend"):
        await db.execute(update(TagSpend).where(TagSpend.hold_id == call_id)
                         .values(amount_micro=consumed, settled=True, created_at=settled_at))
        await db.execute(update(MemberSpend).where(MemberSpend.hold_id == call_id)
                         .values(amount_micro=consumed, settled=True, created_at=settled_at))
    return consumed


async def settle_to_in_transaction(
    db: AsyncSession, call_id: str, payee_org_id: int, *, actual_micro: int | None = None,
    meta: dict | None = None,
) -> int:
    """Close a hold and credit the settled amount to `payee_org_id` as an `earned` block — a hub
    seller's price. `actual_micro` is the real price for a
    variable-price tool (the sum of a script's ctx.charge lines): that much
    is settled, and the rest of the reserved hold is refunded to the payer. `None` settles the FULL
    reserved hold (a flat price). One transaction, two ledger entries: a `settle` on the payer (meta
    names the payee) and a `grant` on the payee (block kind `earned`, meta names the payer's run).
    The invariant holds on BOTH teams at every instant: the payer's balance was debited at reserve,
    only the settled part is consumed here and the rest is refunded; the payee's balance and blocks
    rise together. No margin: the seller's price is the seller's, whole (round 3 q4). Returns the
    amount moved; 0 when the hold was already closed (a double settle moves nothing twice). Does not
    commit."""
    mark_money(db, "settle_to", org_id=payee_org_id, call_id=call_id)
    hold = await _claim_hold(db, call_id)
    if hold is None:
        return 0
    amount = hold.amount_micro
    pay = amount if actual_micro is None else min(amount, max(0, int(actual_micro)))
    settled_at = _now()
    consumed, shortfall = await _consume_blocks(db, hold.org_id, pay, call_id, hold.endpoint_id,
                                                purchased_only=hold.purchased_only)
    spent_delta = consumed - (amount if hold.created_at >= _day_start(settled_at) else 0)
    # A refund and a seller credit update two existing balances. Acquire those locks in the same
    # order as multi-org batches, AFTER consuming blocks. Exact-cost payments only update the
    # payee, and must not acquire an otherwise unnecessary payer balance lock.
    if consumed > 0 and (amount != consumed or spent_delta) and hold.org_id != payee_org_id:
        with money_stage(db, "lock_transfer_balances"), db.no_autoflush:
            await db.execute(select(Org.id).where(Org.id.in_([hold.org_id, payee_org_id]))
                             .order_by(Org.id).with_for_update(key_share=True))
    if amount != consumed or spent_delta:
        await _add_balance(db, hold.org_id, amount - consumed, spent_delta_micro=spent_delta,
                           at=settled_at)
    await _entry(
        db, org_id=hold.org_id, kind="settle", amount_micro=-consumed, call_id=call_id,
        endpoint_id=hold.endpoint_id, created_at=settled_at,
        meta={**(meta or {}), "payee_org_id": payee_org_id, "reserved_micro": amount,
              "settled_micro": pay, "consumed_micro": consumed, "refunded_micro": amount - consumed,
              "margin": 0.0, "block_shortfall_micro": shortfall})
    with money_stage(db, "update_tag_spend"):
        await db.execute(update(TagSpend).where(TagSpend.hold_id == call_id)
                         .values(amount_micro=consumed, settled=True, created_at=settled_at))
        await db.execute(update(MemberSpend).where(MemberSpend.hold_id == call_id)
                         .values(amount_micro=consumed, settled=True, created_at=settled_at))
    if consumed > 0:
        block = CreditBlock(id=_id(), org_id=payee_org_id, kind="earned",
                            amount_micro=consumed, remaining_micro=consumed)
        db.add(block)
        await _add_balance(db, payee_org_id, consumed)
        await _entry(db, org_id=payee_org_id, kind="grant", amount_micro=consumed, block_id=block.id,
                     call_id=call_id, endpoint_id=hold.endpoint_id, created_at=settled_at,
                     meta={**(meta or {}), "block_kind": "earned", "payer_org_id": hold.org_id})
    return consumed


async def release(db: AsyncSession, call_id: str, *, reason: str = "", meta: dict | None = None) -> int:
    """Return a hold in FULL and close it — the call produced nothing billable (provider 5xx, network
    error, our own crash before relay). Returns the amount returned; 0 if the hold is already gone.
    Commits."""
    amount, claimed = await _release_in_transaction(db, call_id, reason=reason, meta=meta)
    if claimed:
        await db.commit()
    return amount


async def release_in_transaction(
    db: AsyncSession, call_id: str, *, reason: str = "", meta: dict | None = None,
) -> int:
    """Stage a full hold release in the caller-owned transaction."""
    amount, _ = await _release_in_transaction(db, call_id, reason=reason, meta=meta)
    return amount


async def _release_in_transaction(
    db: AsyncSession, call_id: str, *, reason: str = "", meta: dict | None = None,
) -> tuple[int, bool]:
    mark_money(db, "release", call_id=call_id)
    hold = await _claim_hold(db, call_id)
    if hold is None:
        return 0, False
    return await _release_claimed(db, call_id, hold, reason=reason, meta=meta), True


async def _release_claimed(
    db: AsyncSession, call_id: str, hold: _ClaimedHold, *, reason: str = "",
    meta: dict | None = None,
) -> int:
    amount = hold.amount_micro
    # Same rule as settle: a hold counted today leaves today's counter; an older one never was in it.
    released_at = _now()
    spent_delta = -amount if hold.created_at >= _day_start(released_at) else 0
    if amount or spent_delta:
        await _add_balance(db, hold.org_id, amount, spent_delta_micro=spent_delta, at=released_at)
    await _entry(db, org_id=hold.org_id, kind="release", amount_micro=amount, call_id=call_id,
                 endpoint_id=hold.endpoint_id, meta={**(meta or {}), "reason": reason})
    # Nothing was billable, so nothing is attributable: the tag rows go with the hold. Leaving them
    # would bill a builder's user for a call the provider never completed.
    with money_stage(db, "delete_tag_spend"):
        await db.execute(delete(TagSpend).where(TagSpend.hold_id == call_id))
        await db.execute(delete(MemberSpend).where(MemberSpend.hold_id == call_id))
    return amount


class HoldClose(NamedTuple):
    """One existing settle or release to compose into an atomic batch."""

    call_id: str
    settle: bool
    actual_micro: int | None = None
    reason: str = ""
    meta: dict | None = None


async def close_holds_in_transaction(db: AsyncSession, closings: Sequence[HoldClose]) -> list[int]:
    """Close a batch without interleaving Hold, CreditBlock and Org lock acquisition.

    The caller owns commit/rollback and must enter before other money writes in this transaction.
    Claim all holds in ID order, lock the complete block set once, then apply closes in org order.
    Within each org the original operation/consumption order is preserved. Results follow input
    order; already-claimed holds (including repeated IDs in this batch) return zero.
    """
    mark_money(db, "batch_close", batch_size=len(closings))
    for closing in closings:
        mark_money(db, call_id=closing.call_id)
    results = [0] * len(closings)
    first: dict[str, int] = {}
    for index, closing in enumerate(closings):
        first.setdefault(closing.call_id, index)
    claimed: list[tuple[int, _ClaimedHold]] = []
    for call_id, index in sorted(first.items()):
        hold = await _claim_hold(db, call_id)
        if hold is not None:
            claimed.append((index, hold))
    block_orgs = {
        hold.org_id for index, hold in claimed
        if closings[index].settle and (
            hold.amount_micro if closings[index].actual_micro is None
            else max(0, with_margin(int(closings[index].actual_micro)))
        ) > 0
    }
    blocks_by_org: dict[int, list[CreditBlock]] = {org_id: [] for org_id in block_orgs}
    if block_orgs:
        for block in await _lock_blocks(db, block_orgs):
            blocks_by_org[block.org_id].append(block)
    for index, hold in sorted(claimed, key=lambda item: (item[1].org_id, item[0])):
        closing = closings[index]
        if closing.settle:
            results[index] = await _settle_claimed(
                db, closing.call_id, hold, closing.actual_micro, meta=closing.meta,
                blocks=blocks_by_org.get(hold.org_id, []))
        else:
            results[index] = await _release_claimed(
                db, closing.call_id, hold, reason=closing.reason, meta=closing.meta)
    return results


async def _lock_blocks(db: AsyncSession, org_ids: set[int]) -> list[CreditBlock]:
    # Lock order is independent of consumption priority. A batch must keep this fixed collection:
    # querying again after a balance write could acquire a concurrently funded block out of order.
    for org_id in org_ids:
        mark_money(db, org_id=org_id)
    with money_stage(db, "lock_blocks"):
        return list((await db.execute(
            select(CreditBlock).where(CreditBlock.org_id.in_(org_ids), CreditBlock.remaining_micro > 0)
            .order_by(CreditBlock.org_id, CreditBlock.id).with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().all())


async def _consume_blocks(
    db: AsyncSession, org_id: int, amount_micro: int, call_id: str, endpoint_id: str,
    *, blocks: list[CreditBlock] | None = None, purchased_only: bool = False,
) -> tuple[int, int]:
    """Draw `amount_micro` from the org's blocks, promotional-first then oldest-purchased-first.
    Returns (consumed, shortfall). Does NOT commit — the caller's transaction owns it.
    `purchased_only` draws from purchased blocks alone; a shortfall there is not taken from free
    credit.

    Consumption is capped by what the blocks actually hold: a shortfall is reported, never invented
    as negative `remaining_micro`.
    """
    if amount_micro <= 0:
        return 0, 0
    # FOR UPDATE: two concurrent settles both read remaining=100, both subtract in memory, last
    # write wins and one draw is LOST - the blocks then show more credit than the ledger's truth.
    # Postgres locks the rows; SQLite ignores FOR UPDATE and is single-writer anyway.
    # Lock in unique primary-key order so concurrent settles cannot acquire blocks in reverse
    # order. This is NOT consumption priority: keep the promotional/age sort below unchanged.
    if blocks is None:
        blocks = await _lock_blocks(db, {org_id})
    blocks.sort(key=lambda b: (_KIND_ORDER.get(b.kind, 99), b.created_at or _now(), b.id))
    allowed: set[int] = set()
    if purchased_only and any(b.kind == "campaign" for b in blocks):
        allowed = set((await db.execute(select(PromoCampaign.id).where(
            PromoCampaign.video_allowed.is_(True),
            PromoCampaign.id.in_({b.campaign_id for b in blocks if b.campaign_id is not None})))).scalars())
    left, consumed = amount_micro, 0
    for block in blocks:
        if purchased_only and not (block.kind == "purchased"
                                   or (block.kind == "campaign" and block.campaign_id in allowed)):
            continue
        if left <= 0:
            break
        take = min(block.remaining_micro, left)
        block.remaining_micro -= take
        left -= take
        consumed += take
    return consumed, left


def hold_ttl_s() -> int:
    """How long a hold may stay open before it is presumed stranded: the relay's own upstream
    timeout plus a grace window for our settle to land."""
    s = get_settings()
    return int(s.call_timeout_s) + int(s.hold_grace_s)


async def reap_stale_holds(db: AsyncSession, *, org_id: int | None = None, limit: int = 100) -> int:
    """Release holds older than `hold_ttl_s()` — a call that old cannot still be settling, so the
    money belongs back in the balance. `org_id=None` sweeps every org (for an admin/ops call);
    `reserve` passes its own org, which is the lazy strategy that keeps this off any scheduler.
    Returns how many were released. Commits (via `release`)."""
    mark_money(db, "reap", org_id=org_id)
    cutoff = _now() - timedelta(seconds=hold_ttl_s())
    deferred = select(AsyncTaskRecord.call_id).where(
        AsyncTaskRecord.call_id == Hold.id, AsyncTaskRecord.status == "pending").exists()
    q = (select(Hold).where(Hold.created_at < cutoff, Hold.allowance.is_(False), ~deferred)
         .order_by(Hold.created_at).limit(limit))
    if org_id is not None:
        q = q.where(Hold.org_id == org_id)
    with money_stage(db, "reap_scan"):
        stale = (await db.execute(q)).scalars().all()
    for hold in stale:
        await release(db, hold.id, reason="stale_hold_reaped",
                      meta={"age_s": int((_now() - hold.created_at).total_seconds())})
    return len(stale)


async def spent_today(db: AsyncSession, org_id: int) -> int:
    """Micro-USD this org has committed since midnight UTC: everything SETTLED today plus everything
    still HELD from today - the number a daily spend cap is checked against.

    Runs on EVERY metered call, inside the reserve transaction, on an api-pool connection, so its
    cost is the platform's throughput: ONE primary-key read of the org row. The counter is kept by
    reserve/settle/release inside the balance UPDATE (`_spent_today_values`).
    `spent_today_from_ledger` is the same number from the journal, for reconciliation.

    Deliberately not "sum of reserve entries": a reserve is refunded at settle, so counting both would
    double-charge every call. Settled + still-open is exactly the money that is gone or promised.
    """
    row = (await db.execute(
        select(Org.spent_today_micro, Org.spent_today_day).where(Org.id == org_id))).one_or_none()
    if row is None or row[1] != _now().date():
        return 0  # nothing has moved for this org today; the first movement will stamp the day
    return int(row[0])


async def spent_today_from_ledger(db: AsyncSession, org_id: int) -> int:
    """The same number computed from the journal - two range aggregates over `(org_id, created_at)`.

    NOT on the call path. This is the reconciliation view of the counter: what `spent_today` must
    agree with, and what a test asserts it against. `reconcile.py` and an operator who distrusts
    the counter read this; a bigger cap check does not.
    """
    since = _day_start()
    settled = (await db.execute(
        select(func.coalesce(func.sum(LedgerEntry.amount_micro), 0)).where(
            LedgerEntry.org_id == org_id, LedgerEntry.kind == "settle", LedgerEntry.created_at >= since)
    )).scalar() or 0
    held = (await db.execute(
        select(func.coalesce(func.sum(Hold.amount_micro), 0)).where(
            Hold.org_id == org_id, Hold.created_at >= since)
    )).scalar() or 0
    return int(-settled) + int(held)  # settle entries are negative (money leaving); holds are positive


async def member_spent_since(db: AsyncSession, membership_id: int, since: datetime) -> int:
    """What one member has committed since `since`: settled spend plus money still held, the
    figure their daily spend limit is checked against. One indexed aggregate. Rows exist only while
    a limit applies to the member, so spend made before it applied is not counted."""
    total = (await db.execute(
        select(func.coalesce(func.sum(MemberSpend.amount_micro), 0)).where(
            MemberSpend.membership_id == membership_id, MemberSpend.created_at >= since)
    )).scalar() or 0
    return int(total)


async def members_spent_since(db: AsyncSession, org_id: int, since: datetime) -> dict[int, int]:
    """`member_spent_since` for every member of one team, grouped in SQL."""
    rows = (await db.execute(
        select(MemberSpend.membership_id, func.coalesce(func.sum(MemberSpend.amount_micro), 0))
        .where(MemberSpend.org_id == org_id, MemberSpend.created_at >= since)
        .group_by(MemberSpend.membership_id)
    )).all()
    return {int(member): int(total) for member, total in rows}


def record_free_tag_calls_in_transaction(db: AsyncSession, org_id: int, call_id: str,
                                         tags: dict[str, str]) -> None:
    """A free call served without a hold: its tag rows, $0 and settled, so the per-tag call
    counts still see it. No balance moves and no row is locked; the caller commits."""
    now = _now()
    for dim, val in tags.items():
        db.add(TagSpend(org_id=org_id, dim=dim, val=val, hold_id=call_id, amount_micro=0,
                        settled=True, created_at=now))


async def holdless_calls(db: AsyncSession, org_id: int, call_ids: list[str],
                         tags: dict[str, str] | None) -> set[str]:
    """Which of these are free calls served without a hold, carrying every one of `tags`: known
    by their tag rows alone. A call with a ledger entry is judged by that entry's own tags."""
    rows = (await db.execute(select(TagSpend.hold_id, TagSpend.dim, TagSpend.val).where(
        TagSpend.org_id == org_id, TagSpend.hold_id.in_(call_ids),
        ~select(LedgerEntry.id).where(LedgerEntry.org_id == org_id,
                                      LedgerEntry.call_id == TagSpend.hold_id).exists()))).all()
    found: dict[str, dict[str, str]] = {}
    for call_id, dim, val in rows:
        found.setdefault(call_id, {})[dim] = val
    wanted = (tags or {}).items()
    return {call_id for call_id, own in found.items() if wanted <= own.items()}


async def charged_micro(db: AsyncSession, org_id: int, call_ids: Sequence[str]) -> dict[str, int]:
    """What each of these calls cost the team: its `settle` entry, 0 once its hold was released, or
    its charge while that waits to be applied. One with none of these is left out."""
    # The queue first: a fold moves a charge into the ledger in one transaction, so a call is in the
    # first read or the second, and the entry wins when it is in both.
    queued = (await db.execute(select(CallCharge.call_id, CallCharge.amount_micro).where(
        CallCharge.org_id == org_id, CallCharge.call_id.in_(call_ids)))).tuples().all()
    settled = case((LedgerEntry.kind == "settle", -LedgerEntry.amount_micro), else_=0)
    entries = (await db.execute(select(LedgerEntry.call_id, func.sum(settled)).where(
        LedgerEntry.org_id == org_id, LedgerEntry.call_id.in_(call_ids),
        LedgerEntry.kind.in_(("settle", "release"))).group_by(LedgerEntry.call_id))).tuples().all()
    return {**dict(queued), **{call_id: int(amount) for call_id, amount in entries}}


async def tag_calls_since(db: AsyncSession, org_id: int, dim: str, val: str, since: datetime) -> int:
    """How many billable calls one tag has made since `since`.

    Counted from `TagSpend`, NOT from `CallRecord`, for two reasons that both silently broke a cap:
    audit rows are shed under load, so a call-count cap would let a burst straight through exactly
    when it matters; and `CallRecord` only carries the PRIMARY dimension, so a cap on any other
    declared dimension matched nothing and never fired at all.

    Counts BILLABLE calls: a team calling on its own key writes no tag row, and a released call has
    its rows deleted. That is the right grain for a reseller's plan limit — say so in the docs.
    """
    row = (await db.execute(select(
        select(func.count()).select_from(TagSpend).where(
            TagSpend.org_id == org_id, TagSpend.dim == dim, TagSpend.val == val,
            TagSpend.created_at >= since).scalar_subquery(),
        select(func.count()).select_from(CallCharge).where(
            *_queued_tag(org_id, dim, val)).scalar_subquery(),
    ))).one()
    return int(row[0] or 0) + int(row[1] or 0)


def _queued_tag(org_id: int, dim: str, val: str) -> list:
    """A tagged allowance call's charge still in the queue: its tag rows are written when it is
    folded, so until then a cap reads it here. Read in the same statement as the tag rows: a fold
    committing between two statements moves a charge from the queue into rows the first one
    already read. Every queued charge counts, whenever it queued: its tag rows are dated by the
    fold, which is still to come, so they fall in the current day and month."""
    return [CallCharge.org_id == org_id, CallCharge.meta[("tags", dim)].as_string() == val]


async def calls_by_tag(db: AsyncSession, org_id: int, dim: str, since: datetime) -> dict[str, int]:
    """Billable call counts for every value of one tag key, grouped in SQL over the same index."""
    rows = (await db.execute(
        select(TagSpend.val, func.count()).where(
            TagSpend.org_id == org_id, TagSpend.dim == dim, TagSpend.created_at >= since)
        .group_by(TagSpend.val)
    )).all()
    return {val: int(n) for val, n in rows}


async def tag_dims(db: AsyncSession, org_id: int) -> list[str]:
    """Every tag key this team has sent, in key order, one index probe per key.

    A plain DISTINCT reads every tag row the team ever wrote (Postgres before 18 cannot skip
    through an index), so the walk asks for the next key after the last one found instead."""
    seen = select(func.min(TagSpend.dim).label("dim")).where(
        TagSpend.org_id == org_id).cte("seen", recursive=True)
    later = TagSpend.__table__.alias("later")
    following = select(func.min(later.c.dim)).where(
        later.c.org_id == org_id, later.c.dim > seen.c.dim).scalar_subquery()
    seen = seen.union_all(select(following).where(seen.c.dim.is_not(None)))
    rows = await db.execute(select(seen.c.dim).where(seen.c.dim.is_not(None)))
    return [dim for (dim,) in rows.all()]


async def tag_spent_since(db: AsyncSession, org_id: int, dim: str, val: str, since: datetime) -> int:
    """What one tag has committed since `since` — settled spend PLUS money still held for it.

    The cap read. In-flight holds count at their ESTIMATE, so a burst of concurrent calls is counted
    before any of it settles and the cap errs toward refusing — the correct direction for money.

    This runs on every proxied call whose tag has a spend cap, so its cost must not grow with the
    window. Closed days the rollup holds (`tag_rollup`, the cursor's `[first, next)`) are read from
    `TagSpendDay`, settled rows only; the rest of the window from `TagSpend` itself: the part before
    the rolled days, the part from `next` on (today, and any day not rolled up yet), and every open
    hold's row from the rolled days, found through the team's open holds (an unsettled row lives
    exactly as long as its hold) rather than by scanning those days. The cursor is read first and
    on its own: a day it names is complete and never changes after, and `TagSpend` rows are never
    deleted except by a release (an open hold's row) or the team's deletion, so a run rolling up a
    day in between leaves that day read from `TagSpend`, counted once either way. The rest is one
    statement, for `_queued_tag`'s reason.
    """
    key = (TagSpend.org_id == org_id, TagSpend.dim == dim, TagSpend.val == val)
    rolled = await tag_rollup.rolled_range(db)
    lo = hi = None
    if rolled is not None:
        first, nxt = rolled
        # Only whole days of the window are taken from the rollup.
        whole = since if since == since.replace(hour=0, minute=0, second=0, microsecond=0) else (
            since.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
        lo, hi = max(first, whole), nxt
    if lo is None or lo >= hi:
        parts = [select(func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
            *key, TagSpend.created_at >= since).scalar_subquery()]
    else:
        # Per open hold, correlated on `hold_id`, with every other condition in the FILTER rather
        # than the WHERE: PostgreSQL then has no index to combine with `ix_tagspend_hold_id`, so
        # each hold is one lookup of its own few rows. With `org_id` in the WHERE, or as a join or
        # `IN`, the planner can scan the rolled days' range of the tag's index once per hold; with
        # the date range, it can AND the hold's bitmap with every team's rows of those days. A
        # hold's id is its call's, unique, and the hold is the team's, so its tag rows are too.
        held = select(func.sum(TagSpend.amount_micro).filter(
            TagSpend.dim == dim, TagSpend.val == val, TagSpend.settled.is_(False),
            TagSpend.created_at >= lo, TagSpend.created_at < hi,
        )).where(TagSpend.hold_id == Hold.id).correlate(Hold).scalar_subquery()
        parts = [
            select(func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
                *key, TagSpend.created_at >= since, TagSpend.created_at < lo).scalar_subquery(),
            select(func.coalesce(func.sum(TagSpendDay.amount_micro), 0)).where(
                TagSpendDay.org_id == org_id, TagSpendDay.dim == dim, TagSpendDay.val == val,
                TagSpendDay.day >= tag_rollup.day_str(lo),
                TagSpendDay.day < tag_rollup.day_str(hi)).scalar_subquery(),
            select(func.coalesce(func.sum(held), 0)).where(Hold.org_id == org_id).scalar_subquery(),
            select(func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
                *key, TagSpend.created_at >= hi).scalar_subquery(),
        ]
    row = (await db.execute(select(
        *parts,
        select(func.coalesce(func.sum(CallCharge.amount_micro), 0)).where(
            *_queued_tag(org_id, dim, val)).scalar_subquery(),
    ))).one()
    return sum(int(part or 0) for part in row)


async def tag_invoice_since(db: AsyncSession, org_id: int, dim: str, val: str, since: datetime) -> int:
    """What one tag actually SPENT since `since` — settled rows only.

    The invoice read, deliberately not the same function as `tag_spent_since`. An open hold is not
    spend: billing it would charge for work in flight and then charge again when it settles.
    """
    total = (await db.execute(
        select(func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
            TagSpend.org_id == org_id, TagSpend.dim == dim, TagSpend.val == val,
            TagSpend.settled.is_(True), TagSpend.created_at >= since)
    )).scalar() or 0
    return int(total)


async def spend_by_tag(db: AsyncSession, org_id: int, dim: str, since: datetime) -> dict[str, int]:
    """Settled spend for every value of one tag key — `{"cust_8123": 41234, ...}`. What a builder
    invoices from. Grouped in SQL over the same index the cap uses; no JSON folding, so it stays
    portable across sqlite and Postgres (see reconcile.py's docstring for why that matters)."""
    rows = (await db.execute(
        select(TagSpend.val, func.coalesce(func.sum(TagSpend.amount_micro), 0)).where(
            TagSpend.org_id == org_id, TagSpend.dim == dim,
            TagSpend.settled.is_(True), TagSpend.created_at >= since)
        .group_by(TagSpend.val)
    )).all()
    return {val: int(total) for val, total in rows}


async def spend_since(db: AsyncSession, org_id: int, since: datetime) -> dict:
    """What this org has actually SPENT on platform keys since `since`: total micro-USD and how many
    calls it took. One aggregate over the settle entries — the ledger, not the audit table, is the
    authority on money (audit rows are allowed to be lost; ledger rows are not)."""
    # Postgres uses the partial settle index only when the predicate is a constant in the
    # statement; a bound `kind` would let a cached generic plan fall back to the heap walk.
    row = (await db.execute(
        select(func.coalesce(func.sum(LedgerEntry.amount_micro), 0), func.count()).where(
            LedgerEntry.org_id == org_id, LedgerEntry.kind == literal_column("'settle'"),
            LedgerEntry.created_at >= since)
    )).first()
    total, calls = (row[0] or 0, row[1] or 0) if row else (0, 0)
    return {"spend_micro": int(-total), "spend_usd": usd(int(-total)), "billed_calls": int(calls)}


async def balance_of(db: AsyncSession, org_id: int) -> int:
    return int((await db.execute(select(Org.balance_micro).where(Org.id == org_id))).scalar() or 0)


async def blocks_of(db: AsyncSession, org_id: int) -> list[CreditBlock]:
    rows = (await db.execute(
        select(CreditBlock).where(CreditBlock.org_id == org_id).order_by(CreditBlock.created_at.desc())
    )).scalars().all()
    return list(rows)


async def entries_of(db: AsyncSession, org_id: int, *, limit: int = 50, offset: int = 0) -> list[LedgerEntry]:
    rows = (await db.execute(
        select(LedgerEntry).where(LedgerEntry.org_id == org_id)
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .offset(offset).limit(limit)
    )).scalars().all()
    return list(rows)


async def noted_credits_of(db: AsyncSession, org_id: int, *, limit: int = 20) -> list[LedgerEntry]:
    """The team's credits that carry a `customer_note`, newest first."""
    note = LedgerEntry.meta["customer_note"].as_string()
    return list((await db.execute(
        select(LedgerEntry).where(LedgerEntry.org_id == org_id, LedgerEntry.kind == "grant", note.is_not(None))
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc()).limit(limit)
    )).scalars().all())


async def open_holds_of(db: AsyncSession, org_id: int) -> list[Hold]:
    rows = (await db.execute(
        select(Hold).where(Hold.org_id == org_id).order_by(Hold.created_at)
    )).scalars().all()
    return list(rows)
