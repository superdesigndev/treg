"""One overflow attempt's claim on its aggregator's daily budget: taken before the request, closed
exactly once after it.

The budget is one `OverflowSpend` row per (aggregator, UTC day), shared by every team and process.
Each write is its own short transaction: a wait for that row never holds another lock."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ...domain.capacity import overflow_spend as overflow_spend_ledger
from ...infra.db import session_maker

log = logging.getLogger("treg.overflow")


@dataclass
class BudgetClaim:
    aggregator: str
    estimate_micro: int
    direct_micro: int
    day: str = field(default_factory=overflow_spend_ledger.utc_day)
    outbound: bool = False
    actual_micro: int | None = None
    closed: bool = False


async def take(aggregator: str, estimate_micro: int, direct_micro: int,
               cap_micro: int) -> BudgetClaim | None:
    """Claim the estimate, or None when the day's budget has no room for it."""
    claim = BudgetClaim(aggregator, estimate_micro, direct_micro)
    async with session_maker() as db:
        row = await overflow_spend_ledger.reserve_in_transaction(
            db, aggregator, estimate_micro, cap_micro, day=claim.day)
        await db.commit()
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


async def close(claim: BudgetClaim) -> None:
    """Return the claim of an attempt that never went out, or reconcile it to the actual spend.
    Once; never raises an error, since the caller's answer does not depend on it."""
    if claim.closed:
        return
    claim.closed = True
    calls, cost, delta = _correction(claim)
    try:
        async with session_maker() as db:
            await overflow_spend_ledger.add_in_transaction(
                db, claim.aggregator, cost, delta, calls=calls, day=claim.day)
            await db.commit()
    except Exception:
        log.exception("overflow budget correction failed for %s", claim.aggregator)
