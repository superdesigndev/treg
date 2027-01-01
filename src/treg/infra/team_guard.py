"""A team's guards: transaction-scoped advisory locks keyed by the team's id.

A writer of rows that name a team with no foreign key holds one shared; the team's deletion holds
it exclusive just before it deletes the team row, so a writer that got in first commits before the
deletion's last pass, and one that comes later finds no team. It replaces the row lock
(`FOR KEY SHARE` on `org`) a foreign key check or a share-locking read takes. That row lock, beside
the balance writes on the same row, makes PostgreSQL write a MultiXact per new locker; an advisory
lock lives in the lock manager and writes none (data-model.md, "Call-path tables have no foreign
key to `org`"). The allowance charge writer holds the hold guard shared in place of a key-share
lock on the team's allowance hold row, which folds and refills update (money.md, "Allowance: one
hold for many calls").

PostgreSQL only. SQLite has neither row locks nor advisory locks: every function here succeeds at
once, and the deletion runs alone on its file lock.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Integer

# The two-key form of PostgreSQL's advisory locks: a namespace, then the team's id. One guard per
# writer that must not take a row lock, each taken exclusive at its own point:
# - TEAM_GUARD, the fold's: exclusive just before the team row, after the blocks and holds a fold
#   may be waiting on, so a fold holding it shared never waits for the deletion.
# - AUDIT_GUARD, the `callrecord` writers': exclusive before the walk, so a batch holding it shared
#   never waits on a `callrecord` row the walk has locked.
# - HOLD_GUARD, the allowance charge writer's (a team has one allowance hold): exclusive by
#   whatever may delete that hold, before it locks the hold row or claims a queued charge, so a
#   writer holding it shared never waits on a row the deleter has locked.
# - ERASURE_GUARD, the `callrecord` writers' too: exclusive by an erasure of a team that stays. A batch waits
#   for it, where AUDIT_GUARD would have it drop the rows. An erasure takes AUDIT_GUARD shared, then this,
#   then the copy lock (`call_record_partitions.wait_for_copy_batches`), then rows, `callobjectpending` last.
#   A batch takes it before any row, and never waits for AUDIT_GUARD.
TEAM_GUARD = 0x7465616D  # "team"
AUDIT_GUARD = 0x61756474  # "audt"
HOLD_GUARD = 0x686F6C64  # "hold"
ERASURE_GUARD = 0x65726173  # "eras"


def _postgres(db: AsyncSession) -> bool:
    return db.get_bind().dialect.name == "postgresql"


async def share(db: AsyncSession, org_id: int, *, guard: int = TEAM_GUARD) -> None:
    """Hold the team's guard shared until this transaction ends, waiting while a deletion of the
    team holds it (bounded by the transaction's `lock_timeout`, when it set one)."""
    if _postgres(db):
        await db.execute(select(func.pg_advisory_xact_lock_shared(guard, org_id)))


async def share_if_there(db: AsyncSession, org_id: int, *, guard: int = TEAM_GUARD) -> bool:
    """`share`, then whether the team still exists: what a writer of one team's row asks before
    the insert a foreign key would otherwise have rejected."""
    await share(db, org_id, guard=guard)
    return (await db.execute(text("SELECT 1 FROM org WHERE id = :id"), {"id": org_id})).first() is not None


async def try_share(db: AsyncSession, org_ids: Iterable[int], *,
                    guard: int = TEAM_GUARD) -> set[int]:
    """Hold the guard shared of each team that no deletion holds or waits for, without waiting,
    until this transaction ends. Returns the teams whose guard this transaction now holds."""
    wanted = sorted(set(org_ids))
    if not wanted or not _postgres(db):
        return set(wanted)
    rows = await db.execute(
        text("SELECT id FROM unnest(:ids) AS t(id) "
             "WHERE pg_try_advisory_xact_lock_shared(:ns, id)")
        .bindparams(bindparam("ids", type_=ARRAY(Integer))),
        {"ids": wanted, "ns": guard})
    return set(rows.scalars())


async def share_all(db: AsyncSession, org_ids: Iterable[int], *, guard: int) -> None:
    """`share` for several teams, in the order of their ids."""
    if (wanted := sorted(set(org_ids))) and _postgres(db):
        await db.execute(text("SELECT pg_advisory_xact_lock_shared(:ns, id) FROM unnest(:ids) AS t(id)")
                         .bindparams(bindparam("ids", type_=ARRAY(Integer))), {"ids": wanted, "ns": guard})


async def exclusive(db: AsyncSession, org_id: int, *, guard: int = TEAM_GUARD) -> None:
    """Hold the team's guard exclusive until this transaction ends: wait for every writer holding
    it shared to end, and keep new ones out (a waiting request already turns `try_share` away)."""
    if _postgres(db):
        await db.execute(select(func.pg_advisory_xact_lock(guard, org_id)))


async def exclusive_all(db: AsyncSession, org_ids: Iterable[int], *, guard: int) -> None:
    """`exclusive` for several teams, in the order of their ids, the one order every holder of
    more than one of them uses."""
    for org_id in sorted(set(org_ids)):
        await exclusive(db, org_id, guard=guard)
