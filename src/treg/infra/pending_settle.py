"""The pending-settle mark: a note in the shared store that a call the provider answered owes a
settle that the database did not take (a statement timeout, an exhausted pool), so whoever closes
its hold next settles it instead of releasing it (money.md "A settle the database did not take").

The process that failed keeps retrying in memory; the mark is what survives that process. The
stale-hold reaper reads it for the holds it is about to close, so a hold whose call is owed a
charge is settled at that charge, once, by whichever of the two claims it first.

Optional work throughout: a store that is slow, down or wrong reads as no mark, and a hold with no
mark is released by the reaper as before. A write or a clear that fails is left to the mark's own
lifetime.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from typing import NamedTuple

from . import kv

# Long past any hold's reaper age, so a reaper that runs late still finds the mark; short enough
# that a mark nobody reads does not stay in the store for good.
TTL_S = 7 * 24 * 3600
# The reaper reads marks inside the reserve's money session, which holds a connection: below the
# store's own limit for optional work, so a store that hangs costs that session this long at most,
# and its holds are released as unmarked ones.
_READ_WAIT_S = 0.1


class Pending(NamedTuple):
    """What the failed settle would have written: the provider's cost (None: the hold's amount),
    the settle entry's meta, the archived question it pays for (org id, key hash), whose
    paid-question mark goes with the settle, and the overflow spend the settle records
    (aggregator, cost, delta against treg's direct price)."""

    actual_micro: int | None
    meta: dict
    archive_use: tuple[int, str] | None = None
    overflow_spend: tuple[str, int, int] | None = None


def _key(call_id: str) -> str:
    return f"treg:pending-settle:v1:{call_id}"


async def remember(items: Iterable[tuple[str, Pending]]) -> bool:
    """Write one mark per call. True when the store took every one."""
    store = kv.store()
    written = await asyncio.gather(*(
        store.set_text(_key(call_id), json.dumps(
            {"actual_micro": pending.actual_micro, "meta": pending.meta,
             "archive_use": list(pending.archive_use) if pending.archive_use else None,
             "overflow_spend": list(pending.overflow_spend) if pending.overflow_spend else None},
            separators=(",", ":"), default=str), TTL_S)
        for call_id, pending in items))
    return all(written)


async def read(call_ids: list[str]) -> dict[str, Pending]:
    """The marks of these calls that the store holds; a call with none, or one that cannot be
    read within `_READ_WAIT_S`, is left out."""
    if not call_ids:
        return {}
    try:
        async with asyncio.timeout(_READ_WAIT_S):
            raws = await kv.store().get_texts([_key(c) for c in call_ids])
    except TimeoutError:
        return {}
    found: dict[str, Pending] = {}
    for call_id, raw in zip(call_ids, raws):
        if raw is None:
            continue
        try:
            value = json.loads(raw)
            actual = value.get("actual_micro")
            meta = value.get("meta")
            use = value.get("archive_use")
            spend = value.get("overflow_spend")
        except (ValueError, AttributeError):
            continue
        if (actual is not None and (type(actual) is not int or actual < 0)) or not isinstance(meta, dict):
            continue
        if use is not None and not (isinstance(use, list) and len(use) == 2
                                    and type(use[0]) is int and isinstance(use[1], str)):
            continue
        if spend is not None and not (isinstance(spend, list) and len(spend) == 3
                                      and isinstance(spend[0], str)
                                      and all(type(v) is int for v in spend[1:])):
            continue
        found[call_id] = Pending(actual, meta, (use[0], use[1]) if use else None,
                                 (spend[0], spend[1], spend[2]) if spend else None)
    return found


async def forget(call_ids: Iterable[str]) -> None:
    store = kv.store()
    await asyncio.gather(*(store.clear_flag(_key(call_id)) for call_id in call_ids))
