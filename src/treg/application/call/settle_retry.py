"""Hold closes the database did not take, tried again until they land.

A call the provider answered is owed its settle. When the settle transaction fails twice (a
statement timeout, an exhausted pool, a deadlock), the call has already been answered; giving up
would leave the hold for the stale-hold reaper, which refunds it and treg pays the provider. So
the close is handed here: kept in memory and tried again with growing pauses, one fresh
transaction at a time, until it is written or its hold is found closed by another path. Each
hold is still closed exactly once, by its claim (`money._claim_hold`), whoever gets there first.

A settle handed here also leaves a mark in the shared store (`infra.pending_settle`): the reaper,
in this process or another, settles a stale hold so marked at the same charge instead of
releasing it, so a process that dies with closes still queued does not turn them into refunds.

Nothing here holds a connection while it waits: a pass opens one money session per close, after
the pause, and the first close that fails again ends the pass (the database is still not taking
them, and the next pass comes after a longer pause).

Every outcome is logged as `settle_retry outcome=...`: `settled` (written here), `closed_elsewhere`
(another path closed the hold first: the reaper, settling from the mark or, with no mark, refunding),
`gave_up` (still failing after `_GIVE_UP_S`; the mark is left for the reaper).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from ... import archive
from ...domain import money as ledger
from ...domain.capacity import overflow_spend as overflow_spend_ledger
from ...infra import money_admission, pending_settle
from ...infra.db import session_maker
from ...infra.money_session import money_session
from ...infra.money_trace import mark_money, money_stage
from . import allowance as allowance_runtime

log = logging.getLogger("treg.ledger")
# The reaper's settle of a marked hold does what a settle here does around the ledger.
ledger.set_owed_settle_hooks(ledger.OwedSettleHooks(
    note_archive_use=archive.note_org_use_in_transaction,
    add_overflow_spend=overflow_spend_ledger.add_in_transaction,
    overran=allowance_runtime.overran, freeze=allowance_runtime.freeze))

_FIRST_PAUSE_S = 1.0
_LONGEST_PAUSE_S = 30.0
# Past this the close stops being tried here; a settle's mark stays for the reaper.
_GIVE_UP_S = 3600.0
# A process this far behind is not draining: what comes after is left to the marks and the reaper.
_MAX_QUEUED = 10_000


@dataclass
class Retry:
    """One failed hold close, or a routed call's batch of them, as its transaction would have
    written it. Lists are parallel to `closes`."""

    closes: list[ledger.HoldClose]
    payer_org_ids: list[int | None]
    reserved_micro: list[int | None]
    archive_uses: list[tuple[int, str] | None]
    overflow_spend: tuple[str, int, int] | None = None
    what: str = ""
    attempts: int = 0
    born: float = field(default_factory=time.monotonic)


_queue: list[Retry] = []
_task: asyncio.Task | None = None
_trying = [0]


def queued() -> int:
    """Closes not written yet, the one being tried included."""
    return len(_queue) + _trying[0]


async def hand_over(item: Retry) -> None:
    """Keep `item` to be tried again. Queued before anything is awaited, so a cancel cannot lose
    it; then each settle in it is marked in the shared store for the reaper."""
    global _task
    try:
        money_admission.require_balance_orgs(item.payer_org_ids)
    except money_admission.AdmissionRefused:
        log.error("settle_retry outcome=not_queued what=%s calls=%s: missing org identity",
                  item.what, [c.call_id for c in item.closes])
        return
    if len(_queue) >= _MAX_QUEUED:
        log.error("settle_retry outcome=not_queued what=%s calls=%s: %d closes already queued; "
                  "left to the pending-settle marks and the reaper",
                  item.what, [c.call_id for c in item.closes], len(_queue))
    else:
        _queue.append(item)
        loop = asyncio.get_running_loop()
        if _task is None or _task.done() or _task.get_loop() is not loop:
            _task = loop.create_task(_run(), name="treg-settle-retry")
    # The overflow spend is the batch's, written once with the close that writes it.
    owed = [(c.call_id, pending_settle.Pending(
                c.actual_micro, dict(c.meta or {}), use,
                item.overflow_spend if len(item.closes) == 1 else None))
            for c, use in zip(item.closes, item.archive_uses) if c.settle]
    if owed and not await pending_settle.remember(owed):
        log.warning("settle_retry pending-settle marks not written for %s; a crash before the "
                    "retry lands leaves these holds to be refunded", [c for c, _ in owed])


async def _run() -> None:
    pause = _FIRST_PAUSE_S
    while _queue:
        await asyncio.sleep(pause)
        failed = await _pass()
        pause = min(pause * 2, _LONGEST_PAUSE_S) if failed else _FIRST_PAUSE_S


async def _pass() -> bool:
    """Try the queued closes in order until one fails. True when one failed."""
    while _queue:
        item = _queue.pop(0)
        _trying[0] += 1
        try:
            await _attempt(item)
        except asyncio.CancelledError:
            # Rolled back with its session; tried again by whoever runs the next pass.
            _queue.insert(0, item)
            raise
        except Exception as exc:  # whatever the fault, the close is tried again
            item.attempts += 1
            if time.monotonic() - item.born >= _GIVE_UP_S:
                log.error("settle_retry outcome=gave_up what=%s calls=%s attempts=%s: %s",
                          item.what, [c.call_id for c in item.closes], item.attempts, exc,
                          exc_info=True)
                continue
            _queue.insert(0, item)
            log.warning("settle_retry attempt %s for %s failed: %s", item.attempts, item.what, exc)
            return True
        finally:
            _trying[0] -= 1
    return False


async def drain() -> int:
    """Stop the background pass and run one now (shutdown, tests): returns what is still queued
    afterwards, whose settles keep their pending-settle marks."""
    global _task
    task, _task = _task, None
    if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if _queue:
        await _pass()
    if _queue:
        log.error("settle_retry %d closes still queued at shutdown; left to their pending-settle "
                  "marks and the reaper", len(_queue))
    return len(_queue)


async def _attempt(item: Retry) -> None:
    settles = any(c.settle for c in item.closes)
    orgs = money_admission.require_balance_orgs(item.payer_org_ids)
    async with (
        money_admission.admit(orgs, operation="deferred" if settles else "release"),
        money_session(session_maker()) as db,
    ):
        mark_money(db, "deferred", batch_size=len(item.closes))
        amounts = await ledger.close_holds_claimed_in_transaction(db, item.closes)
        uses = [use for close, use, amount in zip(item.closes, item.archive_uses, amounts)
                if close.settle and amount is not None and use is not None]
        if uses:
            with money_stage(db, "archive_use"):
                await archive.note_org_uses_in_transaction(db, uses)
        # The aggregator's spend goes with the close that writes it: a hold closed elsewhere may
        # be a settle whose commit was not acknowledged, which wrote it already.
        if item.overflow_spend is not None and any(a is not None for a in amounts):
            with money_stage(db, "overflow_spend"):
                await overflow_spend_ledger.add_in_transaction(db, *item.overflow_spend)
        overran = sorted({
            org_id for org_id, amount, reserved
            in zip(item.payer_org_ids, amounts, item.reserved_micro)
            if org_id is not None and amount is not None
            and await allowance_runtime.overran(db, org_id, amount, reserved)})
        await db.commit()
        # Handed over before the session's cleanup is awaited: a cancel there would requeue a
        # close whose next attempt finds the hold gone and owes no freeze.
        frozen = [allowance_runtime.freeze(org_id) for org_id in overran]
    for tried in frozen:
        if tried is not None:
            await asyncio.shield(tried)
    for close, amount in zip(item.closes, amounts):
        if amount is None:
            log.warning("settle_retry outcome=closed_elsewhere call_id=%s settle=%s what=%s "
                        "attempts=%s", close.call_id, close.settle, item.what, item.attempts + 1)
        else:
            log.info("settle_retry outcome=settled call_id=%s settle=%s charged_micro=%s what=%s "
                     "attempts=%s", close.call_id, close.settle, amount if close.settle else 0,
                     item.what, item.attempts + 1)
    await pending_settle.forget(c.call_id for c in item.closes if c.settle)
