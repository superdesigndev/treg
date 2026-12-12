"""One overflow attempt's claim on its aggregator's daily budget: taken before the request, closed
exactly once after it.

The budget is one `OverflowSpend` row per (aggregator, UTC day), shared by every team and process.
Each write is its own short transaction: a wait for that row never holds another lock. A process
writes it one transaction at a time, so however many attempts run, at most one database connection
waits for that row; the others wait their turn without one. An attempt that cannot claim soon is
given up, and the caller gets the provider's own answer."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import text

from ...domain.capacity import overflow_spend as overflow_spend_ledger
from ...infra.db import is_db_busy, session_maker
from ...infra.money_session import bound_lock_wait, lock_timed_out

log = logging.getLogger("treg.overflow")

# How long an attempt waits to claim: for this process's turn, then for another process's lock.
TAKE_WAIT_S = 0.25
TAKE_LOCK_WAIT_MS = 250
# A correction that could not be written is tried again after this, doubling up to the cap, until
# it is: other processes read the row, so it must not wait for this one's next call.
RETRY_FIRST_S = 0.05
RETRY_MAX_S = 2.0
# How long the flusher waits for the row. Nobody waits for the flusher, and staying in the row's
# lock queue is what puts its correction ahead of any claim made after the row frees: another
# process's conditional claim is decided on the row as the correction leaves it.
FLUSH_LOCK_WAIT_MS = 30_000


@dataclass
class BudgetClaim:
    aggregator: str
    estimate_micro: int
    direct_micro: int
    day: str = field(default_factory=overflow_spend_ledger.utc_day)
    outbound: bool = False
    actual_micro: int | None = None
    closed: bool = False


class _Writer:
    """This process's turn at one aggregator's budget rows, and the corrections waiting for it.
    One per aggregator: a lock on one aggregator's row must not hold up another's."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.turn = asyncio.Lock()
        # (aggregator, day) -> calls, cost, delta: attempts that end together share one write.
        self.corrections: dict[tuple[str, str], tuple[int, int, int]] = {}
        # The one task writing them, retrying until none waits.
        self.flusher: asyncio.Task | None = None
        self.passes = 0


_writers: dict[str, _Writer] = {}


def _writer(aggregator: str) -> _Writer:
    loop = asyncio.get_running_loop()
    writer = _writers.get(aggregator)
    if writer is None or writer.loop is not loop:
        writer = _writers[aggregator] = _Writer(loop)
    return writer


async def take(aggregator: str, estimate_micro: int, direct_micro: int, cap_micro: int,
               before_claim: Callable[[], None] | None = None) -> BudgetClaim | None:
    """Claim the estimate, or None: no room left today, or the budget row is too busy.
    `before_claim` runs once the day is known to have room, before anything is written: a call
    it refuses never writes the row, and a spent budget is still the answer it gets."""
    claim = BudgetClaim(aggregator, estimate_micro, direct_micro)
    writer = _writer(aggregator)
    turn = writer.turn
    try:
        async with asyncio.timeout(TAKE_WAIT_S):
            await turn.acquire()
    except TimeoutError:
        log.warning("overflow budget busy for %s (this process's turn)", aggregator)
        return None
    try:
        # A correction still waiting may be what makes the day look spent: the claim writes it
        # first rather than wait for the flusher's next try.
        await _write_waiting(writer, TAKE_LOCK_WAIT_MS)
        unwritten = writer.corrections.get((aggregator, claim.day), (0, 0, 0))[1]
        if unwritten > 0:
            # Spent beyond its estimate and not yet on the row: the row's total is too low.
            log.warning("overflow budget correction pending for %s", aggregator)
            return None
        async with session_maker() as db:
            # A conflicting upsert locks the row even when its WHERE refuses, so a spent budget
            # is read first; a plain read waits for no lock.
            spent = await overflow_spend_ledger.spent_today(db, aggregator, day=claim.day)
            row = None
            if spent + estimate_micro <= cap_micro:
                if before_claim is not None:
                    before_claim()
                await bound_lock_wait(db, TAKE_LOCK_WAIT_MS)
                row = await overflow_spend_ledger.reserve_in_transaction(
                    db, aggregator, estimate_micro, cap_micro, day=claim.day)
                await db.commit()
    except Exception as exc:
        if not (lock_timed_out(exc) or is_db_busy(exc)):
            raise
        log.warning("overflow budget busy for %s (%s)", aggregator, type(exc).__name__)
        return None
    finally:
        turn.release()
    if row is None:
        log.warning("overflow budget reached for %s (estimate %d, cap %d)", aggregator,
                    estimate_micro, cap_micro)
        return None
    return claim


def _correction(claim: BudgetClaim) -> tuple[int, int, int]:
    """(calls, cost, delta) that turn the claim into what the attempt really spent. An attempt
    that reached the aggregator and reported no fee keeps its estimate."""
    if not claim.outbound:
        return 0, -claim.estimate_micro, 0
    actual = claim.estimate_micro if claim.actual_micro is None else claim.actual_micro
    return 1, actual - claim.estimate_micro, actual - claim.direct_micro


def _queue(writer: _Writer, key: tuple[str, str], correction: tuple[int, int, int]) -> None:
    waiting = writer.corrections.get(key, (0, 0, 0))
    writer.corrections[key] = tuple(a + b for a, b in zip(waiting, correction))


def close(claim: BudgetClaim) -> None:
    """Return the claim of an attempt that never went out, or reconcile it to the actual spend.
    Once. The write runs in a task of its own and nobody waits for it: the caller's answer,
    already settled, must not wait for a row every team shares."""
    if claim.closed:
        return
    claim.closed = True
    writer = _writer(claim.aggregator)
    _queue(writer, (claim.aggregator, claim.day), _correction(claim))
    # The flusher's last check for work and its end happen in one step, so one that is still
    # running will see this correction.
    if writer.flusher is None or writer.flusher.done():
        writer.flusher = asyncio.create_task(_write_corrections(writer))


async def drain() -> None:
    """Wait until every correction waiting now is written or the flusher has tried it once more
    (tests)."""
    loop = asyncio.get_running_loop()
    for writer in [w for w in _writers.values() if w.loop is loop]:
        target = writer.passes + 1
        while (writer.flusher is not None and not writer.flusher.done()
               and writer.passes < target and (writer.corrections or writer.turn.locked())):
            await asyncio.sleep(0.005)


async def _write_corrections(writer: _Writer) -> None:
    delay = RETRY_FIRST_S
    while True:
        async with writer.turn:
            written = await _write_waiting(writer)
            writer.passes += 1
            if written:
                return
        await asyncio.sleep(delay)
        delay = min(delay * 2, RETRY_MAX_S)


async def _wait_for_row(db, lock_wait_ms: int) -> None:
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text(f"SET LOCAL lock_timeout = '{int(lock_wait_ms)}ms'"))


async def _write_waiting(writer: _Writer, lock_wait_ms: int = FLUSH_LOCK_WAIT_MS) -> bool:
    """Write every correction waiting in this process; the caller holds the turn. True once none
    waits. One that could not be written stays queued for the flusher's next try; until then the
    day's row only reads as more spent than it is."""
    while writer.corrections:
        key, correction = writer.corrections.popitem()
        committing = False
        try:
            async with session_maker() as db:
                await _wait_for_row(db, lock_wait_ms)
                calls, cost, delta = correction
                await overflow_spend_ledger.add_in_transaction(
                    db, key[0], cost, delta, calls=calls, day=key[1])
                committing = True
                await db.commit()
        except BaseException as exc:
            # A failed commit may still have landed: writing it twice could free budget
            # that was spent. A cancelled claim that was writing it puts it back too.
            if not committing:
                _queue(writer, key, correction)
            if not isinstance(exc, Exception):
                raise
            log.warning("overflow budget correction failed for %s", key[0], exc_info=True)
            return False
    return True
