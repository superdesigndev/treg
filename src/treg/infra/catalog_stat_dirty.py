"""The single writer of the lossy endpoint/day correction queue.

Audit marks corrected days; the catalog worker seeds, acknowledges, defers and prunes them,
and keeps the position of an unfinished recount on the marker.
Every operation stays inside its caller's transaction and never commits.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import case, delete, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import EndpointDayStat, EndpointStatDirty
from ..timeutil import utcnow_naive

RETRY_FIRST_S = 60
RETRY_MAX_S = 1800


def _insert(db: AsyncSession):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


async def mark_dirty(db: AsyncSession, keys: Collection[tuple[str, str]], *,
                     now: datetime | None = None) -> None:
    """Queue each distinct bucket once; a new correction preserves its age and retry budget.

    Use a fixed key order across audit batches so simultaneous writers acquire marker locks in
    the same order. The audit correction and these markers commit or roll back together; this
    helper never commits.
    """
    ordered = sorted(set(keys))
    if not ordered:
        return
    at = now or utcnow_naive()
    values = [dict(endpoint_id=endpoint_id, day=day, revision=1, queued_at=at, retry_at=at)
              for endpoint_id, day in ordered]
    stmt = _insert(db)(EndpointStatDirty).values(values)
    await db.execute(stmt.on_conflict_do_update(
        index_elements=["endpoint_id", "day"],
        set_={"revision": EndpointStatDirty.revision + 1}))


async def seed_legacy(db: AsyncSession, mutable_ids: Collection[str], since_day: str,
                      now: datetime) -> None:
    """Queue old mutable buckets once, retaining any correction or backoff already present."""
    if not mutable_ids:
        return
    buckets = select(EndpointDayStat.endpoint_id, EndpointDayStat.day,
                     literal(1), literal(now), literal(now)).where(
        EndpointDayStat.endpoint_id.in_(mutable_ids), EndpointDayStat.day >= since_day,
        EndpointDayStat.terminal_reconciled.is_(False)).order_by(
            EndpointDayStat.endpoint_id, EndpointDayStat.day)
    stmt = _insert(db)(EndpointStatDirty).from_select(
        ["endpoint_id", "day", "revision", "queued_at", "retry_at"], buckets)
    await db.execute(stmt.on_conflict_do_nothing(index_elements=["endpoint_id", "day"]))


def _at_least(column, value: datetime):
    return case((column < value, value), else_=column)


async def save_scan(db: AsyncSession, endpoint_id: str, day: str, scan: dict, *, at: datetime) -> None:
    """Keep the position and counts of an unfinished recount; the day goes behind those that waited
    longer. Progress ends a row of failures."""
    await db.execute(update(EndpointStatDirty).where(
        EndpointStatDirty.endpoint_id == endpoint_id, EndpointStatDirty.day == day)
        .values(scan=scan, failures=0, retry_at=_at_least(EndpointStatDirty.retry_at, at)))


async def acknowledge(db: AsyncSession, endpoint_id: str, day: str, revision: int, *,
                      scanned_at: datetime, at: datetime) -> None:
    """Clear covered work, retaining newer corrections with the successful scan's age bound.

    A revision changed during the scan is still dirty, but the replacement covered all source
    evidence visible at scan start. Count its remaining wait from that conservative lower bound,
    never from completion, and never move a newly created marker's time backwards. The caller
    commits this only with a successful full replacement; failures retain their original age.
    """
    await db.execute(delete(EndpointStatDirty).where(
        EndpointStatDirty.endpoint_id == endpoint_id, EndpointStatDirty.day == day,
        EndpointStatDirty.revision == revision))
    await db.execute(update(EndpointStatDirty).where(
        EndpointStatDirty.endpoint_id == endpoint_id, EndpointStatDirty.day == day,
        EndpointStatDirty.revision > revision).values(
            scan=None, failures=0, queued_at=_at_least(EndpointStatDirty.queued_at, scanned_at),
            retry_at=_at_least(EndpointStatDirty.retry_at, at)))


async def defer(db: AsyncSession, endpoint_id: str, day: str, at: datetime) -> tuple[int, datetime]:
    """Back off a failed repair, longer after each failure in a row and never for good, without
    changing its age, its saved scan or any concurrent correction revision. Returns the failures in
    a row and the time of the next try."""
    failures = (await db.execute(update(EndpointStatDirty).where(
        EndpointStatDirty.endpoint_id == endpoint_id, EndpointStatDirty.day == day)
        .values(failures=EndpointStatDirty.failures + 1)
        .returning(EndpointStatDirty.failures))).scalar_one_or_none() or 0
    wait = min(RETRY_FIRST_S * 2 ** min(max(failures - 1, 0), 10), RETRY_MAX_S)
    retry_at = at + timedelta(seconds=wait)
    await db.execute(update(EndpointStatDirty).where(
        EndpointStatDirty.endpoint_id == endpoint_id, EndpointStatDirty.day == day)
        .values(retry_at=retry_at))
    return failures, retry_at


async def prune(db: AsyncSession, since_day: str) -> None:
    """Discard corrections for buckets which have aged out of the published window."""
    await db.execute(delete(EndpointStatDirty).where(EndpointStatDirty.day < since_day))


async def marked_days(db: AsyncSession, before: datetime) -> list[str]:
    """The days with a correction queued before that moment."""
    return list((await db.execute(select(EndpointStatDirty.day).where(
        EndpointStatDirty.queued_at < before).distinct())).scalars())


async def clear(db: AsyncSession, day: str, before: datetime) -> None:
    """Drop the corrections of a day that was read again whole, those queued before that. One that
    audit is writing now is left for the next time, so neither waits for the other."""
    keys = list((await db.execute(select(EndpointStatDirty.endpoint_id)
                                  .where(EndpointStatDirty.day == day, EndpointStatDirty.queued_at < before)
                                  .with_for_update(skip_locked=True))).scalars())
    for start in range(0, len(keys), 500):
        await db.execute(delete(EndpointStatDirty).where(
            EndpointStatDirty.day == day, EndpointStatDirty.endpoint_id.in_(keys[start:start + 500])))
